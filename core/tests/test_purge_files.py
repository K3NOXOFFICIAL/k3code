"""Test _purge_files: it returns the files a purge deletes."""
from unittest.mock import MagicMock, patch

from k3code.commands import learned_cmd
from k3code.learning import gotchas


def test_purge_files_empty(tmp_path):
    ctx = MagicMock()
    ctx.learning = None
    with patch("k3code.commands.learned_cmd.home", return_value=tmp_path), patch(
        "k3code.commands.learned_cmd.project_id", return_value="test"
    ):
        result = learned_cmd._purge_files(ctx, tmp_path)
        assert result == []


def test_purge_files_one(tmp_path):
    ctx = MagicMock()
    ctx.learning = None

    pid = "test"
    dir_name = gotchas.project_dir_name(pid)
    auto_file = tmp_path / "projects" / dir_name / "gotchas.auto.md"
    auto_file.parent.mkdir(parents=True, exist_ok=True)
    auto_file.write_text("- gotcha\n")

    with patch("k3code.commands.learned_cmd.home", return_value=tmp_path), patch(
        "k3code.commands.learned_cmd.project_id", return_value=pid
    ):
        result = learned_cmd._purge_files(ctx, tmp_path)
        assert len(result) == 1
        assert result[0] == auto_file
