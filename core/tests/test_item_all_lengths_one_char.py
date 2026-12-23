"""Test Item with all fields mixed lengths and one-char combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_one_char():
    single_char_id = "a"
    long_kind = "b" * 20
    medium_path = Path("/tmp/" + "c" * 10)
    long_text = "d" * 50
    single_char_meta = "e"
    item = Item(
        id=single_char_id,
        kind=long_kind,
        path=medium_path,
        text=long_text,
        line=long_text,
        meta=single_char_meta,
    )
    assert item.id == single_char_id
    assert item.kind == long_kind
    assert item.path == medium_path
    assert item.text == long_text
    assert item.meta == single_char_meta


def test_item_all_lengths_one_char_in_row():
    single_char_id = "f"
    long_kind = "g" * 15
    medium_path = Path("/" + "h" * 8)
    long_text = "i" * 40
    single_char_meta = "j"
    item = Item(
        id=single_char_id,
        kind=long_kind,
        path=medium_path,
        text=long_text,
        line=long_text,
        meta=single_char_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_lengths_mixed_one_char():
    very_long_id = "k" * 30
    single_char_kind = "l"
    long_path = Path("/" + "m" * 25)
    medium_text = "n" * 20
    very_long_meta = "o" * 60
    item = Item(
        id=very_long_id,
        kind=single_char_kind,
        path=long_path,
        text=medium_text,
        line=medium_text,
        meta=very_long_meta,
    )
    assert item.id == very_long_id
    assert item.kind == single_char_kind
    assert item.path == long_path
    assert item.text == medium_text
    assert item.meta == very_long_meta
