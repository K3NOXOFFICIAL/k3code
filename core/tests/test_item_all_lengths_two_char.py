"""Test Item with all fields mixed lengths and two-char combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_two_char():
    two_char_id = "ab"
    long_kind = "c" * 20
    medium_path = Path("/tmp/" + "d" * 10)
    long_text = "e" * 50
    two_char_meta = "fg"
    item = Item(
        id=two_char_id,
        kind=long_kind,
        path=medium_path,
        text=long_text,
        line=long_text,
        meta=two_char_meta,
    )
    assert item.id == two_char_id
    assert item.kind == long_kind
    assert item.path == medium_path
    assert item.text == long_text
    assert item.meta == two_char_meta


def test_item_all_lengths_two_char_in_row():
    two_char_id = "hi"
    long_kind = "j" * 15
    medium_path = Path("/" + "k" * 8)
    long_text = "l" * 40
    two_char_meta = "mn"
    item = Item(
        id=two_char_id,
        kind=long_kind,
        path=medium_path,
        text=long_text,
        line=long_text,
        meta=two_char_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_two_char():
    very_long_id = "o" * 30
    two_char_kind = "pq"
    long_path = Path("/" + "r" * 25)
    medium_text = "s" * 20
    very_long_meta = "t" * 60
    item = Item(
        id=very_long_id,
        kind=two_char_kind,
        path=long_path,
        text=medium_text,
        line=medium_text,
        meta=very_long_meta,
    )
    assert item.id == very_long_id
    assert item.kind == two_char_kind
    assert item.path == long_path
    assert item.text == medium_text
    assert item.meta == very_long_meta
