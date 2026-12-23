"""Test Item default values."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_default_meta():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item.meta == ""


def test_item_explicit_meta():
    item = Item(
        id="abc",
        kind="preference",
        path=Path("/tmp/prefs.json"),
        text="hello",
        line="hello",
        meta="confidence=0.8",
    )
    assert item.meta == "confidence=0.8"


def test_item_all_fields():
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="hello", line="- hello", meta="age=5d")
    assert item.id == "abc"
    assert item.kind == "gotcha"
    assert item.path == Path("/tmp/test.md")
    assert item.text == "hello"
    assert item.line == "- hello"
    assert item.meta == "age=5d"
