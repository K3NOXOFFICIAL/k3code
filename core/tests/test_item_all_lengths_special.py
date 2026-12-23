"""Test Item with all fields mixed lengths and special chars combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_lengths_special():
    short_id = "🎯"
    long_kind = "🎉" * 20
    medium_path = Path("/" + "🎁" * 10)
    long_text = "📝" * 50
    short_meta = "🔑"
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


def test_item_all_lengths_special_in_row():
    short_id = "🚀"
    long_kind = "💡" * 15
    medium_path = Path("/" + "🌟" * 8)
    long_text = "🎨" * 40
    short_meta = "🔧"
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


def test_item_all_lengths_mixed_special():
    very_long_id = "🎪" * 30
    short_kind = "🎭"
    long_path = Path("/" + "🎵" * 25)
    medium_text = "🎬" * 20
    very_long_meta = "🎨" * 60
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
