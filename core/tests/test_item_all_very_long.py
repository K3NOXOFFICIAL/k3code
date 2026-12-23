"""Test Item with all fields very long combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_very_long():
    long_id = "a" * 50
    long_kind = "b" * 50
    long_path = Path("/" + "c" * 200)
    long_text = "d" * 200
    long_meta = "e" * 200
    item = Item(
        id=long_id,
        kind=long_kind,
        path=long_path,
        text=long_text,
        line=long_text,
        meta=long_meta,
    )
    assert item.id == long_id
    assert item.kind == long_kind
    assert item.path == long_path
    assert item.text == long_text
    assert item.meta == long_meta


def test_item_all_fields_very_long_in_row():
    long_id = "f" * 40
    long_kind = "g" * 40
    long_path = Path("/" + "h" * 150)
    long_text = "i" * 150
    long_meta = "j" * 150
    item = Item(
        id=long_id,
        kind=long_kind,
        path=long_path,
        text=long_text,
        line=long_text,
        meta=long_meta,
    )
    row = item.row()
    assert row is not None


def test_item_all_fields_extremely_long():
    long_id = "k" * 100
    long_kind = "l" * 100
    long_path = Path("/" + "m" * 300)
    long_text = "n" * 300
    long_meta = "o" * 300
    item = Item(
        id=long_id,
        kind=long_kind,
        path=long_path,
        text=long_text,
        line=long_text,
        meta=long_meta,
    )
    assert item.id == long_id
    assert item.kind == long_kind
    assert item.path == long_path
    assert item.text == long_text
    assert item.meta == long_meta
