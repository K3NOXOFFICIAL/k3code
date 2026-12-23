"""Test Item with different kind and path combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_prefs_with_json_path():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.kind == "prefs"
    assert item.path.suffix == ".json"


def test_item_learned_with_md_path():
    item = Item(id="abc", kind="learned", path=Path("/tmp/learned.md"), text="hello", line="hello")
    assert item.kind == "learned"
    assert item.path.suffix == ".md"


def test_item_custom_with_txt_path():
    item = Item(id="abc", kind="custom", path=Path("/tmp/custom.txt"), text="hello", line="hello")
    assert item.kind == "custom"
    assert item.path.suffix == ".txt"


def test_item_unicode_kind_with_unicode_path():
    item = Item(id="abc", kind="テスト", path=Path("/tmp/設定.json"), text="hello", line="hello")
    assert item.kind == "テスト"
    assert "設定" in str(item.path)
