"""Test Item with all fields very long and special chars combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_long_special():
    long_id = "a" * 25 + "🎯" + "b" * 24
    long_kind = "c" * 20 + "🎉" + "d" * 19
    long_path = Path("/e/" * 20 + "🎁" + "/f")
    long_text = "g" * 50 + "📝" + "h" * 49
    long_meta = "i" * 50 + "🔑" + "j" * 49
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


def test_item_all_fields_long_special_in_row():
    long_id = "k" * 20 + "🚀" + "l" * 19
    long_kind = "m" * 15 + "💡" + "n" * 14
    long_path = Path("/o/" * 15 + "🌟" + "/p")
    long_text = "q" * 40 + "🎨" + "r" * 39
    long_meta = "s" * 40 + "🔧" + "t" * 39
    item = Item(
        id=long_id,
        kind=long_kind,
        path=long_path,
        text=long_text,
        line=long_text,
        meta=long_meta,
    )
    row = item.row()
    assert long_id in row
    assert long_kind in row
    assert long_text in row


def test_item_all_fields_very_long_special():
    long_id = "u" * 35 + "🎪" + "v" * 34
    long_kind = "w" * 30 + "🎭" + "x" * 29
    long_path = Path("/y/" * 30 + "🎨" + "/z")
    long_text = "aa" * 50 + "🎵" + "bb" * 49
    long_meta = "cc" * 50 + "🎬" + "dd" * 49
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
