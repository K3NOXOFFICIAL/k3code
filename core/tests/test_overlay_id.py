"""Test _overlay_id: it extracts the experiment id from a filename."""
from k3code.commands import learned_cmd


def test_overlay_id_with_dash(tmp_path):
    p = tmp_path / "20261220-abc.md"
    assert learned_cmd._overlay_id(p) == "20261220"


def test_overlay_id_without_dash(tmp_path):
    p = tmp_path / "abc.md"
    assert learned_cmd._overlay_id(p) == "abc.md"


def test_overlay_id_multiple_dashes(tmp_path):
    p = tmp_path / "20261220-abc-def.md"
    assert learned_cmd._overlay_id(p) == "20261220"


def test_overlay_id_empty(tmp_path):
    p = tmp_path / ".md"
    assert learned_cmd._overlay_id(p) == ".md"


def test_overlay_id_long(tmp_path):
    p = tmp_path / "20261220-very-long-filename.md"
    assert learned_cmd._overlay_id(p) == "20261220"


def test_overlay_id_no_extension(tmp_path):
    p = tmp_path / "20261220-abc"
    assert learned_cmd._overlay_id(p) == "20261220"
