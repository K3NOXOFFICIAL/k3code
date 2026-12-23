"""Test Item with different id and path combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_id_json_path():
    item = Item(id="a", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.id == "a"
    assert item.path.suffix == ".json"


def test_item_long_id_md_path():
    long_id = "a" * 50
    item = Item(id=long_id, kind="learned", path=Path("/tmp/learned.md"), text="hello", line="hello")
    assert item.id == long_id
    assert item.path.suffix == ".md"


def test_item_uuid_id_txt_path():
    uuid_id = "550e8400-e29b-41d4-a716-446655440000"
    item = Item(id=uuid_id, kind="notes", path=Path("/tmp/notes.txt"), text="hello", line="hello")
    assert item.id == uuid_id
    assert item.path.suffix == ".txt"


def test_item_unicode_id_unicode_path():
    item = Item(id="テスト", kind="prefs", path=Path("/tmp/設定.json"), text="hello", line="hello")
    assert item.id == "テスト"
    assert "設定" in str(item.path)
