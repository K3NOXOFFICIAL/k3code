"""Test _active_overlay_ids: it returns the active experiment ids."""
from unittest.mock import MagicMock

from k3code.commands import learned_cmd


def test_active_overlay_ids_empty():
    exps = MagicMock()
    exps.active.return_value = []
    result = learned_cmd._active_overlay_ids(exps)
    assert result == set()


def test_active_overlay_ids_one():
    exps = MagicMock()
    exps.active.return_value = [{"id": "abc"}]
    result = learned_cmd._active_overlay_ids(exps)
    assert result == {"abc"}


def test_active_overlay_ids_multiple():
    exps = MagicMock()
    exps.active.return_value = [{"id": "abc"}, {"id": "def"}]
    result = learned_cmd._active_overlay_ids(exps)
    assert result == {"abc", "def"}


def test_active_overlay_ids_duplicates():
    exps = MagicMock()
    exps.active.return_value = [{"id": "abc"}, {"id": "abc"}]
    result = learned_cmd._active_overlay_ids(exps)
    assert result == {"abc"}
