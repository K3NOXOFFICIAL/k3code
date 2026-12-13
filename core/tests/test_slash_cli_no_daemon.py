"""`k3code slash` without a running daemon says so in words, and names the headless way to run the command."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from k3code.cli import cli


def test_slash_without_a_daemon_says_it_is_not_running(tmp_path: Path) -> None:
    result = CliRunner().invoke(cli, ["slash", "--socket", str(tmp_path / "no-such.sock"), "/help"])
    assert result.exit_code != 0
    assert "the daemon is not running" in result.output
    assert 'k3code -p "/help"' in result.output
    assert "Errno" not in result.output
