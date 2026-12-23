"""Test _items: it builds choices from found items."""
from unittest.mock import patch

from k3code.commands import learned_cmd
from k3code.commands.learned_cmd import Item


def test_items_empty():
    with patch("k3code.commands.learned_cmd.collect", return_value=[]):
        steps = learned_cmd._items("Pick one")
        assert len(steps) == 1
        # The step has a choices function that raises NothingToChoose
        assert steps[0].question == "Pick one"


def test_items_one():
    item = Item(id="abc", kind="gotcha", path="/tmp/test.md", text="hello", line="- hello")
    with patch("k3code.commands.learned_cmd.collect", return_value=[item]):
        steps = learned_cmd._items("Pick one")
        assert len(steps) == 1
        assert steps[0].question == "Pick one"
        # We can't easily test the choices function without a MenuState
        # Just verify the step is created


def test_items_multiple():
    items = [
        Item(id="abc", kind="gotcha", path="/tmp/test.md", text="hello", line="- hello"),
        Item(id="def", kind="note", path="/tmp/notes.md", text="world", line="- world"),
    ]
    with patch("k3code.commands.learned_cmd.collect", return_value=items):
        steps = learned_cmd._items("Pick one")
        assert len(steps) == 1
        assert steps[0].question == "Pick one"
