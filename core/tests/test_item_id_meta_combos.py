"""Test Item with different id and meta combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_id_short_meta():
    item = Item(id="a", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta="b")
    assert item.id == "a"
    assert item.meta == "b"


def test_item_long_id_long_meta():
    long_id = "a" * 25
    long_meta = "b" * 50
    item = Item(id=long_id, kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=long_meta)
    assert item.id == long_id
    assert item.meta == long_meta


def test_item_uuid_id_json_meta():
    uuid_id = "550e8400-e29b-41d4-a716-446655440000"
    json_meta = '{"key": "value"}'
    item = Item(id=uuid_id, kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello", meta=json_meta)
    assert item.id == uuid_id
    assert item.meta == json_meta


def test_item_unicode_id_unicode_meta():
    item = Item(id="テスト", kind="prefs", path=Path("/tmp/test.json"), text="hello", line="hello", meta="メタデータ")
    assert item.id == "テスト"
    assert item.meta == "メタデータ"
