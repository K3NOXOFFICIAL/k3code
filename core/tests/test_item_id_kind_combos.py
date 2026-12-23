"""Test Item with different id and kind combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_id_prefs_kind():
    item = Item(id="a", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.id == "a"
    assert item.kind == "prefs"


def test_item_long_id_learned_kind():
    long_id = "a" * 50
    item = Item(id=long_id, kind="learned", path=Path("/tmp/learned.md"), text="hello", line="hello")
    assert item.id == long_id
    assert item.kind == "learned"


def test_item_uuid_id_custom_kind():
    uuid_id = "550e8400-e29b-41d4-a716-446655440000"
    item = Item(id=uuid_id, kind="custom", path=Path("/tmp/custom.txt"), text="hello", line="hello")
    assert item.id == uuid_id
    assert item.kind == "custom"


def test_item_unicode_id_unicode_kind():
    item = Item(id="テスト", kind="設定", path=Path("/tmp/test.json"), text="hello", line="hello")
    assert item.id == "テスト"
    assert item.kind == "設定"
