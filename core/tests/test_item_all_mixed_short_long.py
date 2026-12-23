"""Test Item with all fields mixed short and long combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_mixed_short_long():
    short_id = "a"
    long_kind = "b" * 20
    medium_path = Path("/tmp/" + "c" * 10)
    long_text = "d" * 50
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


def test_item_all_fields_mixed_short_long_in_row():
    short_id = "f"
    long_kind = "g" * 15
    medium_path = Path("/" + "h" * 8)
    long_text = "i" * 40
    short_meta = "j"
    item = Item(
        id=short_id,
        kind=long_kind,
        path=medium_path,
        text=long_text,
        line=long_text,
        meta=short_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_fields_mixed_lengths():
    very_long_id = "k" * 30
    short_kind = "l"
    long_path = Path("/" + "m" * 25)
    medium_text = "n" * 20
    very_long_meta = "o" * 60
    item = Item(
        id=very_long_id,
        kind=short_kind,
        path=long_path,
        text=medium_text,
        line=medium_text,
        meta=very_long_meta,
    )
    assert item.id == very_long_id
    assert item.kind == short_kind
    assert item.path == long_path
    assert item.text == medium_text
    assert item.meta == very_long_meta
