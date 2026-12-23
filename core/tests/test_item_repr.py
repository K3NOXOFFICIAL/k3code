"""Test Item.__repr__: debug representation."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_repr_basic():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    repr_str = repr(item)
    assert "Item(" in repr_str
    assert "id='abc'" in repr_str
    assert "kind='preference'" in repr_str
    assert "text='hello'" in repr_str


def test_item_repr_with_meta():
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="hello", line="hello", meta="confidence=0.8")
    repr_str = repr(item)
    assert "meta='confidence=0.8'" in repr_str


def test_item_repr_empty():
    item = Item(id="", kind="", path=Path("/tmp/test.md"), text="", line="")
    repr_str = repr(item)
    assert "id=''" in repr_str
    assert "kind=''" in repr_str
    assert "text=''" in repr_str
