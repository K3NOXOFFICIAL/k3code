"""Test Item with all fields very long and mixed unicode, special chars, and empty."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_very_long_mixed_unicode_special():
    long_id = "あ" * 30 + "🎯" + "b" * 24
    long_kind = "い" * 25 + "🎉" + "d" * 19
    long_path = Path("/う/" * 20 + "🎁" + "/え")
    long_text = "お" * 50 + "📝" + "g" * 49
    long_meta = "か" * 50 + "🔑" + "j" * 49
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


def test_item_all_very_long_mixed_special_unicode():
    long_id = "k" * 20 + "🚀" + "l" * 19
    long_kind = "m" * 15 + "💡" + "n" * 14
    long_path = Path("/テスト/" * 15 + "🌟" + "/テスト2")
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
    assert item.id == long_id
    assert item.kind == long_kind
    assert item.path == long_path
    assert item.text == long_text
    assert item.meta == long_meta


def test_item_all_very_long_mixed_empty():
    long_id = "u" * 35 + "🎪" + ""
    long_kind = "w" * 30 + "🎭" + ""
    long_path = Path("/y/" * 30 + "🎨" + "")
    long_text = "aa" * 50 + "🎵" + ""
    long_meta = "cc" * 50 + "🎬" + ""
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
