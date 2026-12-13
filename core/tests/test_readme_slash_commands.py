"""The README's slash command table lists every command the gateway registers (the docs must not lag the code)."""

from __future__ import annotations

import re
from pathlib import Path

from k3code.commands.builtin import build_registry

README = Path(__file__).resolve().parents[2] / "README.md"


def _slash_section() -> str:
    text = README.read_text(encoding="utf-8")
    return text[text.index("### Slash commands") : text.index("### Permission modes")]


def test_every_registered_slash_command_is_in_the_readme_table() -> None:
    documented = set(re.findall(r"`/([a-z][a-z0-9-]*)", _slash_section()))
    registry = build_registry()
    missing = sorted({cmd.name for cmd in registry._commands.values()} - documented)
    assert not missing, f"commands registered but missing from the README slash table: {missing}"
