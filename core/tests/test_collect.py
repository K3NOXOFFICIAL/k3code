"""Test collect: it collects items from files and preferences."""
from unittest.mock import patch

from k3code.commands import learned_cmd
from k3code.learning.gotchas import project_dir_name


def test_collect_empty(tmp_path):
    with patch("k3code.commands.learned_cmd.home", return_value=tmp_path), patch(
        "k3code.commands.learned_cmd.project_id", return_value="test"
    ):
        items = learned_cmd.collect(tmp_path)
        assert items == []


def test_collect_gotchas(tmp_path):
    pid = "test"
    dir_name = project_dir_name(pid)
    gotchas_file = tmp_path / "projects" / dir_name / "gotchas.md"
    gotchas_file.parent.mkdir(parents=True, exist_ok=True)
    gotchas_file.write_text("- gotcha 1\n- gotcha 2\n")

    with patch("k3code.commands.learned_cmd.home", return_value=tmp_path), patch(
        "k3code.commands.learned_cmd.project_id", return_value=pid
    ):
        items = learned_cmd.collect(tmp_path)
        assert len(items) == 2
        assert items[0].text == "gotcha 1"
        assert items[1].text == "gotcha 2"
