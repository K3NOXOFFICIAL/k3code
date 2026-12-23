"""Test _purge_decisions: it deletes decision log rows."""
from pathlib import Path
from unittest.mock import MagicMock, patch

from k3code.commands import learned_cmd


def test_purge_decisions_without_log():
    ctx = MagicMock()
    ctx.learning = None
    with patch("k3code.commands.learned_cmd.home", return_value=Path("/tmp")):
        result = learned_cmd._purge_decisions(ctx, Path("/tmp"), everything=False)
        assert result == 0


def test_purge_decisions_with_log():
    log = MagicMock()
    log.delete_project.return_value = 5
    ctx = MagicMock()
    ctx.learning = MagicMock()
    ctx.learning.log = log
    result = learned_cmd._purge_decisions(ctx, Path("/tmp"), everything=False)
    assert result == 5
    log.delete_project.assert_called_once()


def test_purge_decisions_everything():
    log = MagicMock()
    log.delete_all.return_value = 10
    ctx = MagicMock()
    ctx.learning = MagicMock()
    ctx.learning.log = log
    result = learned_cmd._purge_decisions(ctx, Path("/tmp"), everything=True)
    assert result == 10
    log.delete_all.assert_called_once()
