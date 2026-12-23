"""Test Item with different id formats."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_short_id():
    item = Item(id="a", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.id == "a"


def test_item_with_long_id():
    long_id = "a" * 50
    item = Item(id=long_id, kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.id == long_id


def test_item_with_uuid_format():
    uuid_id = "550e8400-e29b-41d4-a716-446655440000"
    item = Item(id=uuid_id, kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.id == uuid_id


def test_item_with_unicode_id():
    unicode_id = "テスト"
    item = Item(id=unicode_id, kind="prefs", path=Path("/tmp/test.json"), text="hello", line="hello")
    assert item.id == unicode_id
