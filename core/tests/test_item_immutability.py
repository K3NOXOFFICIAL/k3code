"""Test Item immutability (frozen dataclass)."""
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from k3code.commands.learned_cmd import Item


def test_item_immutable_id():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    with pytest.raises(FrozenInstanceError):
        item.id = "xyz"


def test_item_immutable_kind():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    with pytest.raises(FrozenInstanceError):
        item.kind = "gotcha"


def test_item_immutable_path():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    with pytest.raises(FrozenInstanceError):
        item.path = Path("/tmp/other.json")


def test_item_immutable_text():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="hello", line="hello")
    with pytest.raises(FrozenInstanceError):
        item.text = "new text"
