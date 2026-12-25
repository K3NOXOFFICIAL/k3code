"""`python -m k3code.cli` must expose every command the click group registers (the module guard runs last)."""

from __future__ import annotations

import logging
import re
import subprocess
import sys

import pytest
from click.testing import CliRunner

from k3code import daemon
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
_PROVIDER = "providers:\n- {name: x, kind: %s, base_url: 'http://x', model: m}\n"
#: What a broken config can look like. Each one holds SNIPPETMARK where a secret could be.
_BROKEN = {
    "yaml": _BAD_YAML,
    "value": _BAD_VALUE,
    "list": "- SNIPPETMARK\n",
    "scalar": "SNIPPETMARK\n",
    "not-utf8": b"theme: SNIPPETMARK\xff\n",
    "alias": "theme: *SNIPPETMARK\n",
    "tag": "theme: !SNIPPETMARK x\n",
    "typed-tag": "theme: !!int SNIPPETMARK\n",
    "date": "theme: 2026-13-45\nx: SNIPPETMARK\n",
    "context": "context: {compact_at_tokens: SNIPPETMARK}\n",
    "ultracode": "ultracode: {max_agents: SNIPPETMARK}\n",
    "ultracode-tokens": "ultracode: {max_tokens: SNIPPETMARK}\n",
    "agents": "autonomy: {agents: {max_parallel: SNIPPETMARK}}\n",
    "wake-words": "wake_words: {ultracode: SNIPPETMARK, goal: SNIPPETMARK, ultrathink: SNIPPETMARK}\n",
    "provider-kind": _PROVIDER % "SNIPPETMARK",
    "unknown-key": "mcp: {servers: {SNIPPETMARK: 5}}\n",
    "section-type": "autonomy: [SNIPPETMARK]\n",
    "section-number": "ultracode: 5\nx: SNIPPETMARK\n",
    "key-not-text": "yes: SNIPPETMARK\n5: SNIPPETMARK\n",
}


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
        ["gateway", "--stdio"],
        ["daemon"],
    ],
)
@pytest.mark.parametrize("content", _BROKEN.values(), ids=_BROKEN)
def test_invalid_config_is_a_clean_error(argv, content, tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_bytes(content if isinstance(content, bytes) else content.encode())
    (tmp_path / "spec.yaml").write_text("name: x\n")
    (tmp_path / "recipe.yaml").write_text("title: T\ndescription: D\nprompt: P\n")
    monkeypatch.setenv("K3CODE_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logging, "basicConfig", lambda **_: None)  # keep the test's log handlers

    async def started() -> None:
        raise AssertionError("the daemon was started with a broken config")

    monkeypatch.setattr(daemon, "run_daemon", started)

    result = CliRunner().invoke(cli, argv)

    assert result.exit_code == 78, (argv, result.output, repr(result.exception))
    assert "Traceback" not in result.output
    assert "SNIPPETMARK" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_the_config_error_names_the_known_setting(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text("mcp: {servers: {SNIPPETMARK: 5}}\n")
    result = CliRunner().invoke(cli, ["memory"])
    assert "k3code: error: config: mcp.servers.<key>: invalid value" in result.output


def test_jobs_import_reads_the_config_before_it_stores_a_job(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "config.yaml").write_text(_BAD_VALUE)
    (tmp_path / "spec.yaml").write_text("name: x\n")
    result = CliRunner().invoke(cli, ["jobs", "import", "spec.yaml"])
    assert result.exit_code == 78, result.output
    assert not (tmp_path / "home" / "automation.db").exists()
