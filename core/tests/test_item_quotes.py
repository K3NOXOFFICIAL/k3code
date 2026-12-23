"""Test Item with quotes."""
from pathlib import Path

from k3code.commands.learned_cmd import Item


def test_item_with_single_quotes():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="it's a test", line="it's a test")
    assert "'" in item.text
    assert "'" in item.line


def test_item_with_double_quotes():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text='say "hello"', line='say "hello"')
    assert '"' in item.text
    assert '"' in item.line


def test_item_with_mixed_quotes():
    item = Item(
        id="abc",
        kind="gotcha",
        path=Path("/tmp/test.md"),
        text='He said "it\'s fine"',
        line='He said "it\'s fine"',
    )
    assert '"' in item.text
    assert "'" in item.text
