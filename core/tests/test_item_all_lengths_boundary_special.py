"""Test Item with all fields mixed lengths and all boundary variants and special chars combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_boundary_special():
    empty_id = ""
    single_char_kind = "🎯"
    root_path = Path("/")
    special_text = "🎉"
    special_meta = "📝"
    item = Item(
        id=empty_id,
        kind=single_char_kind,
        path=root_path,
        text=special_text,
        line=special_text,
        meta=special_meta,
    )
    assert item.id == empty_id
    assert item.kind == single_char_kind
    assert item.path == root_path
    assert item.text == special_text
    assert item.meta == special_meta


def test_item_all_lengths_boundary_special_in_row():
    very_long_id = "🚀" * 30
    single_char_kind = "💡"
    short_path = Path("/🌟")
    special_text = "🎨"
    special_meta = "🔧"
    item = Item(
        id=very_long_id,
        kind=single_char_kind,
        path=short_path,
        text=special_text,
        line=special_text,
        meta=special_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_boundary_special():
    empty_id = ""
    two_char_kind = "🎪🎭"
    root_path = Path("/")
    special_text = "🎵"
    special_meta = "🎬"
    item = Item(
        id=empty_id,
        kind=two_char_kind,
        path=root_path,
        text=special_text,
        line=special_text,
        meta=special_meta,
    )
    assert item.id == empty_id
    assert item.kind == two_char_kind
    assert item.path == root_path
    assert item.text == special_text
    assert item.meta == special_meta
