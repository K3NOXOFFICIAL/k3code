"""Test Item with multiple long fields combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_long_text_and_meta():
    long_text = "a" * 100
    long_meta = "b" * 100
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text=long_text, line=long_text, meta=long_meta)
    assert item.text == long_text
    assert item.meta == long_meta


def test_item_with_long_id_and_text():
    long_id = "c" * 50
    long_text = "d" * 100
    item = Item(id=long_id, kind="prefs", path=Path("/tmp/prefs.json"), text=long_text, line=long_text)
    assert item.id == long_id
    assert item.text == long_text


def test_item_with_all_long_fields():
    long_id = "e" * 30
    long_kind = "f" * 20
    long_path = Path("/a/" * 20 + "b")
    long_text = "g" * 50
    long_meta = "h" * 50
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
