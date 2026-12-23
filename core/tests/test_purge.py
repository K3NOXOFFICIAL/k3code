"""Test _purge: it removes what PURGE names."""
from unittest.mock import MagicMock, patch

from k3code.commands import learned_cmd


def test_purge_empty(tmp_path):
    ctx = MagicMock()
    ctx.learning = MagicMock()
    ctx.learning.log = MagicMock()
    ctx.learning.log.delete_project.return_value = 0

    with patch("k3code.commands.learned_cmd.home", return_value=tmp_path), patch(
        "k3code.commands.learned_cmd.project_id", return_value="test"
    ), patch("k3code.commands.learned_cmd._purge_files", return_value=[]):
        result = learned_cmd._purge(ctx, tmp_path, everything=False)
        assert "Purged" in result
        assert "0 file(s)" in result
        assert "0 decision log row(s) of this project" in result


def test_purge_with_files(tmp_path):
    ctx = MagicMock()
    ctx.learning = MagicMock()
    ctx.learning.log = MagicMock()
    ctx.learning.log.delete_project.return_value = 5

    f1 = tmp_path / "file1.md"
    f1.write_text("content")
    f2 = tmp_path / "file2.md"
    f2.write_text("content")

    with patch("k3code.commands.learned_cmd.home", return_value=tmp_path), patch(
        "k3code.commands.learned_cmd.project_id", return_value="test"
    ), patch("k3code.commands.learned_cmd._purge_files", return_value=[f1, f2]):
        result = learned_cmd._purge(ctx, tmp_path, everything=False)
        assert "Purged" in result
        assert "2 file(s)" in result
        assert "5 decision log row(s) of this project" in result
        assert not f1.exists()
        assert not f2.exists()
