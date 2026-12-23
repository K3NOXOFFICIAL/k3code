"""Test forget_text: forget one item by id."""
from pathlib import Path
from unittest.mock import MagicMock, patch

from k3code.commands import learned_cmd
from k3code.commands.learned_cmd import Item


def test_forget_text_not_found():
    with patch("k3code.commands.learned_cmd.collect", return_value=[]):
        exps = MagicMock()
        result = learned_cmd.forget_text(Path("/tmp"), "abc", exps)
        assert "No learned item abc" in result
        assert "See /learned" in result


def test_forget_text_found():
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="hello", line="- hello")
    with patch("k3code.commands.learned_cmd.collect", return_value=[item]), patch(
        "k3code.commands.learned_cmd._forget", return_value="Forgot abc (gotcha)."
    ):
        exps = MagicMock()
        result = learned_cmd.forget_text(Path("/tmp"), "abc", exps)
        assert result == "Forgot abc (gotcha)."
