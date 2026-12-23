"""Test Item with all fields mixed lengths and zero-length combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_zero():
    empty_id = ""
    long_kind = "a" * 20
    medium_path = Path("/tmp/" + "b" * 10)
    long_text = "c" * 50
    empty_meta = ""
    item = Item(
        id=empty_id,
        kind=long_kind,
        path=medium_path,
        text=long_text,
        line=long_text,
        meta=empty_meta,
    )
    assert item.id == empty_id
    assert item.kind == long_kind
    assert item.path == medium_path
    assert item.text == long_text
    assert item.meta == empty_meta


def test_item_all_lengths_zero_in_row():
    empty_id = ""
    long_kind = "d" * 15
    medium_path = Path("/" + "e" * 8)
    long_text = "f" * 40
    empty_meta = ""
    item = Item(
        id=empty_id,
        kind=long_kind,
        path=medium_path,
        text=long_text,
        line=long_text,
        meta=empty_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_zero():
    very_long_id = "g" * 30
    empty_kind = ""
    long_path = Path("/" + "h" * 25)
    medium_text = "i" * 20
    very_long_meta = "j" * 60
    item = Item(
        id=very_long_id,
        kind=empty_kind,
        path=long_path,
        text=medium_text,
        line=medium_text,
        meta=very_long_meta,
    )
    assert item.id == very_long_id
    assert item.kind == empty_kind
    assert item.path == long_path
    assert item.text == medium_text
    assert item.meta == very_long_meta
