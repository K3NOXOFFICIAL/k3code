"""`python -m k3code.cli` must expose every command the click group registers (the module guard runs last)."""

from __future__ import annotations

import re
import subprocess
import sys

import pytest
from click.testing import CliRunner

from k3code.cli import cli


def _help_command_names(help_text: str) -> set[str]:
    """Command names from the `Commands:` section; wrapped help lines are indented past column 2 and skipped."""
    names: set[str] = set()
    in_section = False
    for line in help_text.splitlines():
        if line == "Commands:":
            in_section = True
            continue
        if in_section:
            m = re.match(r"^  (\S+)", line)
            if m:
                names.add(m.group(1))
    return names


def test_python_m_entrypoint_lists_every_registered_command() -> None:
    registered = set(cli.commands)
    assert {"schedule", "slash"} <= registered

    result = subprocess.run(
        [sys.executable, "-m", "k3code.cli", "--help"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    missing = registered - _help_command_names(result.stdout)
    assert not missing, f"missing from `python -m k3code.cli --help`: {sorted(missing)}"


_BAD_YAML = 'providers:\n  - name: x\n    api_key: "SNIPPETMARK\n'
_BAD_VALUE = "providers: 5\nSNIPPETMARK: 1\ndefault_model: SNIPPETMARK\nscope: [SNIPPETMARK]\n"


@pytest.mark.parametrize(
    "argv",
    [
        ["memory"],
        ["prompt", "dump"],
        ["acp"],
        ["acp-run", "someagent", "hi"],
        ["recipe", "run", "recipe.yaml"],
        ["doctor", "--no-probe"],
        ["jobs", "import", "--dialect", "engine", "spec.yaml"],
    ],
)
@pytest.mark.parametrize("content", [_BAD_YAML, _BAD_VALUE], ids=["yaml", "value"])
def test_invalid_config_is_a_clean_error(argv, content, tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(content)
    (tmp_path / "spec.yaml").write_text("name: x\n")
    (tmp_path / "recipe.yaml").write_text("title: T\ndescription: D\nprompt: P\n")
    monkeypatch.setenv("K3CODE_HOME", str(home))
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, argv)

    assert result.exit_code == 78, (argv, result.output, repr(result.exception))
    assert "Traceback" not in result.output
    assert "SNIPPETMARK" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
