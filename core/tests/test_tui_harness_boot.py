"""``Tui.boot`` waits for the ready session, not for the banner or the prompt (the screen is drawn before
session.info arrives, and input sent then can be lost)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

EXIT = Path(__file__).resolve().parents[2] / "scripts" / "exit"


@pytest.fixture
def tui_class(monkeypatch):
    monkeypatch.syspath_prepend(str(EXIT))
    sys.modules.pop("tui_harness", None)
    import tui_harness

    class Screen(tui_harness.Tui):
        def __init__(self, lines: list[str]) -> None:  # no child process: only the screen is played
            self.lines = lines
            self.ever, self._seen = [], set()

        def text(self) -> str:
            return "\n".join(self.lines)

        def pump(self, sec: float = 0.5) -> None:
            time.sleep(0.01)

    return Screen


@pytest.mark.parametrize(
    "lines",
    [
        ["⌘ k3code", "❯ ", "starting k3code…"],
        ["⌘ k3code", "type / for commands", "> ", "starting agent…"],
    ],
)
def test_boot_is_false_while_only_the_banner_and_the_prompt_are_up(tui_class, lines):
    assert tui_class(lines).boot(timeout=0.2) is False


def test_boot_is_true_once_the_status_bar_says_ready(tui_class):
    assert tui_class(["⌘ k3code", "❯ ", "ready │ model │ default"]).boot(timeout=0.2) is True
