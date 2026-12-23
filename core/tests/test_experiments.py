"""Test _experiments: it returns the experiments from a context."""
from unittest.mock import MagicMock, patch

from k3code.commands import learned_cmd
from k3code.learning.optimizer import Experiments


def test_experiments_from_context():
    exps = MagicMock(spec=Experiments)
    ctx = MagicMock()
    ctx.learning = MagicMock()
    ctx.learning.experiments = exps
    result = learned_cmd._experiments(ctx)
    assert result == exps


def test_experiments_without_learning():
    ctx = MagicMock()
    ctx.learning = None
    with patch("k3code.commands.learned_cmd.home", return_value="/tmp"):
        result = learned_cmd._experiments(ctx)
        assert isinstance(result, Experiments)


def test_experiments_without_experiments():
    ctx = MagicMock()
    ctx.learning = MagicMock()
    ctx.learning.experiments = None
    with patch("k3code.commands.learned_cmd.home", return_value="/tmp"):
        result = learned_cmd._experiments(ctx)
        assert isinstance(result, Experiments)
