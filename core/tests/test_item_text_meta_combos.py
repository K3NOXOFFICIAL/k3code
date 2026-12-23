"""Test Item with different text and meta combinations."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_short_text_short_meta():
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text="a", line="a", meta="b")
    assert item.text == "a"
    assert item.meta == "b"


def test_item_long_text_long_meta():
    long_text = "a" * 50
    long_meta = "b" * 50
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text=long_text, line=long_text, meta=long_meta)
    assert item.text == long_text
    assert item.meta == long_meta


def test_item_json_text_json_meta():
    json_text = '{"key": "value"}'
    json_meta = '{"meta": "data"}'
    item = Item(id="abc", kind="prefs", path=Path("/tmp/prefs.json"), text=json_text, line=json_text, meta=json_meta)
    assert item.text == json_text
    assert item.meta == json_meta


def test_item_unicode_text_unicode_meta():
    item = Item(
        id="abc",
        kind="prefs",
        path=Path("/tmp/test.json"),
        text="テキスト",
        line="テキスト",
        meta="メタデータ",
    )
    assert item.text == "テキスト"
    assert item.meta == "メタデータ"
