"""Test Item with all fields two-char combined."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_all_fields_two_char():
    item = Item(id="ab", kind="cd", path=Path("ef"), text="gh", line="ij")
    assert item.id == "ab"
    assert item.kind == "cd"
    assert item.path == Path("ef")
    assert item.text == "gh"
    assert item.line == "ij"


def test_item_all_fields_two_char_with_meta():
    item = Item(id="ab", kind="cd", path=Path("ef"), text="gh", line="ij", meta="kl")
    assert item.id == "ab"
    assert item.kind == "cd"
    assert item.path == Path("ef")
    assert item.text == "gh"
    assert item.line == "ij"
    assert item.meta == "kl"


def test_item_all_fields_two_char_in_row():
    item = Item(id="ab", kind="cd", path=Path("ef"), text="gh", line="ij", meta="kl")
    row = item.row()
    assert row is not None
