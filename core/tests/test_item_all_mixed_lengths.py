"""Test Item with all fields mixed lengths combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_mixed_lengths():
    short_id = "a"
    long_kind = "b" * 50
    medium_path = Path("/tmp/" + "c" * 20)
    long_text = "d" * 100
    short_meta = "e"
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


def test_item_all_fields_different_lengths_in_row():
    very_long_id = "f" * 100
    short_kind = "g"
    long_path = Path("/" + "h" * 100)
    medium_text = "i" * 50
    very_long_meta = "j" * 200
    item = Item(
        id=very_long_id,
        kind=short_kind,
        path=long_path,
        text=medium_text,
        line=medium_text,
        meta=very_long_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_fields_boundary_lengths():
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
    assert item.id == ""
    assert item.kind == "a"
    assert item.path == Path("/")
    assert item.text == "b"
    assert item.meta == "c"
