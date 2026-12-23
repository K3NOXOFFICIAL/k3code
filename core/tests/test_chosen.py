"""Test _chosen: it returns the item whose id follows the subcommand."""
from unittest.mock import MagicMock, patch

from k3code.commands import learned_cmd
from k3code.commands.learned_cmd import Item, NothingToChoose


def test_chosen_found():
    item = Item(id="abc", kind="gotcha", path="/tmp/test.md", text="hello", line="- hello")
    state = MagicMock()
    state.args = ["forget", "abc"]
    with patch("k3code.commands.learned_cmd.collect", return_value=[item]), patch(
        "k3code.commands.learned_cmd.session_cwd", return_value="/tmp"
    ):
        found, copies = learned_cmd._chosen(state)
        assert found == item
        assert copies == 1


def test_chosen_multiple():
    items = [
        Item(id="abc", kind="gotcha", path="/tmp/test.md", text="hello", line="- hello"),
        Item(id="abc", kind="gotcha", path="/tmp/test.md", text="hello", line="- hello"),
    ]
    state = MagicMock()
    state.args = ["forget", "abc"]
    with patch("k3code.commands.learned_cmd.collect", return_value=items), patch(
        "k3code.commands.learned_cmd.session_cwd", return_value="/tmp"
    ):
        found, copies = learned_cmd._chosen(state)
        assert found == items[0]
        assert copies == 2


def test_chosen_not_found():
    state = MagicMock()
    state.args = ["forget", "xyz"]
    with patch("k3code.commands.learned_cmd.collect", return_value=[]), patch(
        "k3code.commands.learned_cmd.session_cwd", return_value="/tmp"
    ):
        try:
            learned_cmd._chosen(state)
            raise AssertionError("Should raise NothingToChoose")
        except NothingToChoose as e:
            assert "xyz" in str(e)
