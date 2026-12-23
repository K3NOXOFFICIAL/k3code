"""Test Item with different id and line combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_id_short_line():
    item = Item(id="a", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="b")
    assert item.id == "a"
    assert item.line == "b"


def test_item_long_id_long_line():
    long_id = "a" * 25
    long_line = "b" * 50
    item = Item(id=long_id, kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line=long_line)
    assert item.id == long_id
    assert item.line == long_line


def test_item_uuid_id_json_line():
    uuid_id = "550e8400-e29b-41d4-a716-446655440000"
    json_line = '{"line": "data"}'
    item = Item(id=uuid_id, kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line=json_line)
    assert item.id == uuid_id
    assert item.line == json_line


def test_item_unicode_id_unicode_line():
    item = Item(id="テスト", kind="prefs", path=Path("/tmp/test.json"), text="hello", line="ライン")
    assert item.id == "テスト"
    assert item.line == "ライン"
