"""A long option that takes a value, written without ``=``, takes the next word as that value even when the word is
``--``: getopt_long gives a required value the next word whatever it is. Before, the option check saw that ``--`` as
the end of the options and checked nothing after it, so ``journalctl --unit -- -f`` ran unasked and followed the
journal forever, and ``journalctl --unit -- --rotate`` wrote it. An optional value takes no next word
(``journalctl --lines --rotate``), so the word after the option is never just skipped either."""

from __future__ import annotations

import pytest

from k3code.permissions import PermissionMode, decide

MODES = [PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS]

ASKS = [
    # the reported reproducers
    "journalctl --unit -- -f",
    "journalctl --grep -- -f",
    "journalctl --identifier -- -f",
    "journalctl --since -- -f",
    "journalctl --user-unit -- --follow",
    "journalctl --unit -- --vacuum-time=1s",
    "journalctl --unit -- --rotate",
    "journalctl --unit -- --setup-keys",
    "journalctl --unit -- -M host",
    # other valued longs and other unlisted options after the `--`
    "journalctl --until -- --flush",
    "journalctl --priority -- -D /var/log/journal",
    "journalctl --output -- --file=x.journal",
    "journalctl --namespace -- --sync",
    "journalctl --case-sensitive -- -f",
    "journalctl --unit '--' -f",
    'journalctl --unit "--" --follow',
    "journalctl -r --unit -- -kf",
    "findmnt --target -- --poll",
    "findmnt --output -- -p",
    "cut --fields -- --bogus a.txt",
    "stat --format -- --bogus a.txt",
    "head --lines -- --bogus a.txt",
    "basename --suffix -- --bogus",
    "du --max-depth -- --bogus",
    "jq --indent -- --rawfile k a.txt -n",
    "yq --width -- --bogus a.txt",
    # an optional value takes no next word: the word after it is still checked (never skipped as its value)
    "journalctl --lines --rotate",
    "journalctl --boot --vacuum-size=1",
    "git log --color --output=x",
    # the short form, as before
    "journalctl -u -- -f",
]

ALLOWED = [
    "journalctl --unit ssh",
    "journalctl --unit=ssh -- -f",
    "journalctl --unit ssh -- -f",
    "journalctl --lines=20 --no-pager",
    "cut --fields=1 -- a.txt",
    "cut --fields 1 a.txt",
    "head --lines 5 a.txt",
    "stat --format=%s a.txt",
]


@pytest.fixture
def project(tmp_path):
    (tmp_path / "a.txt").write_text("x\n")
    return tmp_path


def _action(command: str, mode: PermissionMode, cwd) -> str:
    return decide(mode=mode, tool="bash", args={"command": command}, cwd=cwd).action


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", ASKS)
def test_dashdash_as_the_value_of_a_long_option_ends_no_options(command: str, mode: PermissionMode, project) -> None:
    assert _action(command, mode, project) == "ask", command


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", ALLOWED)
def test_valued_longs_with_a_real_value_stay_allowed(command: str, mode: PermissionMode, project) -> None:
    assert _action(command, mode, project) == "allow", command
