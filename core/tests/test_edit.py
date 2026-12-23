"""Test _edit: it edits items in files."""
from pathlib import Path
from unittest.mock import patch

from k3code.commands import learned_cmd
from k3code.commands.learned_cmd import Item
from k3code.learning.distiller import Preference


def test_edit_not_preference():
    item = Item(id="abc", kind="gotcha", path=Path("/tmp/test.md"), text="hello", line="- hello")
    result = learned_cmd._edit(item, "new text")
    assert "Only preferences can be edited" in result
    assert "abc is a gotcha" in result


def test_edit_preference():
    item = Item(id="abc", kind="preference", path=Path("/tmp/prefs.json"), text="old text", line="old text")
    pref = Preference(text="old text", confidence=0.8, evidence=1, updated=1.0)

    with patch("k3code.commands.learned_cmd.home", return_value=Path("/tmp")), patch(
        "k3code.commands.learned_cmd.distiller.load_preferences", return_value=[pref]
    ), patch("k3code.commands.learned_cmd.distiller.write_preferences_json"), patch(
        "k3code.commands.learned_cmd.distiller.write_auto_section"
    ):
        result = learned_cmd._edit(item, "new text")
        assert result == "Edited abc (preference)."
