"""Test Item equality and hashing (frozen dataclass)."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_equality():
    item1 = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    item2 = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item1 == item2


def test_item_inequality_different_id():
    item1 = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    item2 = Item(id="xyz", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item1 != item2


def test_item_inequality_different_kind():
    item1 = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    item2 = Item(id="abc", kind="gotcha", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert item1 != item2


def test_item_hashing():
    item1 = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    item2 = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    assert hash(item1) == hash(item2)
    # Items can be used in sets
    items = {item1, item2}
    assert len(items) == 1
