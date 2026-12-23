"""Test list_text: the /learned listing."""
from pathlib import Path
from unittest.mock import patch

from k3code.commands import learned_cmd
from k3code.commands.learned_cmd import Item


def test_list_text_empty():
    with patch("k3code.commands.learned_cmd.collect", return_value=[]):
        result = learned_cmd.list_text(Path("/tmp"))
        assert result == "Nothing learned yet for this project or machine."


def test_list_text_one():
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="hello", line="- hello")
    with patch("k3code.commands.learned_cmd.collect", return_value=[item]):
        result = learned_cmd.list_text(Path("/tmp"))
        assert "Learned (forget one: /learned forget <id>):" in result
        assert "abc" in result
        assert "hello" in result


def test_list_text_multiple():
    items = [
        Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="hello", line="- hello"),
        Item(id="def", kind="note", path=Path("/tmp/notes.md"), text="world", line="- world"),
    ]
    with patch("k3code.commands.learned_cmd.collect", return_value=items):
        result = learned_cmd.list_text(Path("/tmp"))
        assert "Learned (forget one: /learned forget <id>):" in result
        assert "abc" in result
        assert "def" in result
