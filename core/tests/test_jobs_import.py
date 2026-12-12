"""k3jobs spec importer: parse + map only (no store writes)."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from k3code.automation.jobs_import import JobSpec, SpecError, parse_k3jobs_spec, to_job_row
from k3code.cli import cli

INTERVAL_SPEC = """\
name: docs-tidy
prompt: |
  Tidy the docs folder, one small fix per cycle.
interval: 85m
cwd: /tmp/work/docs-tidy
models:
  - auto/free
  - auto/coding
max_cycles_per_day: 8
allowed_paths:
  - docs/**
guards:
  hardline: ["sudo"]
"""

CONTINUOUS_SPEC = """\
prompt: Keep triaging the inbox.
model: cheap
allow: ["Bash(git status)"]
idle_backoff: {max_factor: 8, dwell: 2}
mystery_key: 1
"""


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_interval_spec_maps_to_row(tmp_path: Path) -> None:
    spec = parse_k3jobs_spec(_write(tmp_path, "docs-tidy.yaml", INTERVAL_SPEC))
    assert isinstance(spec, JobSpec)
    row = to_job_row(spec)
    assert row == {
        "name": "docs-tidy",
        "prompt": "Tidy the docs folder, one small fix per cycle.\n",
        "interval": "85m",
        "mode": "interval",
        "forever": True,
        "cwd": "/tmp/work/docs-tidy",
        "model": "auto/free",
        "permission_mode": "auto",
        "allow": [],
        "max_cycles_per_day": 8,
    }


def test_old_concepts_become_warnings_not_silent(tmp_path: Path) -> None:
    spec = parse_k3jobs_spec(_write(tmp_path, "docs-tidy.yaml", INTERVAL_SPEC))
    joined = "\n".join(spec.warnings)
    assert "allowed_paths" in joined and "not applied" in joined
    assert "guards" in joined and "hardline" in joined and "not applied" in joined
    assert "k3jobs/docs-tidy" in joined
    assert "KILL" in joined
    assert "auto/coding" in joined  # extra models of the rotation are not mapped


def test_missing_interval_is_continuous_and_name_falls_back_to_stem(tmp_path: Path) -> None:
    spec = parse_k3jobs_spec(_write(tmp_path, "inbox-triage.yaml", CONTINUOUS_SPEC))
    row = to_job_row(spec)
    assert row["name"] == "inbox-triage"
    assert row["interval"] is None
    assert row["mode"] == "continuous"
    assert row["model"] == "cheap"
    assert row["allow"] == ["Bash(git status)"]
    assert row["cwd"] is None
    assert "max_cycles_per_day" not in row


def test_unknown_key_is_a_warning_not_dropped_silently(tmp_path: Path) -> None:
    spec = parse_k3jobs_spec(_write(tmp_path, "inbox-triage.yaml", CONTINUOUS_SPEC))
    assert any("mystery_key" in w and "unknown" in w for w in spec.warnings)
    assert any("idle_backoff" in w for w in spec.warnings)


def test_missing_prompt_is_an_error() -> None:
    with pytest.raises(SpecError, match="prompt"):
        parse_k3jobs_spec("name: nope\ninterval: 5m\n")


def test_text_input_needs_a_name() -> None:
    with pytest.raises(SpecError, match="name"):
        parse_k3jobs_spec("prompt: hello\n")


def test_non_mapping_and_bad_yaml_are_errors() -> None:
    with pytest.raises(SpecError, match="mapping"):
        parse_k3jobs_spec("- just\n- a list\n")
    with pytest.raises(SpecError, match="YAML"):
        parse_k3jobs_spec("name: [unclosed\n")


def test_cli_import_defaults_to_dry_run(tmp_path: Path) -> None:
    good = _write(tmp_path, "inbox-triage.yaml", CONTINUOUS_SPEC)
    result = CliRunner().invoke(cli, ["jobs", "import", str(good)])
    assert result.exit_code == 0, result.output
    assert "dry run" in result.output.lower()
    assert '"name": "inbox-triage"' in result.output
    assert "mystery_key" in result.output


def test_cli_import_apply_is_not_available_yet(tmp_path: Path) -> None:
    good = _write(tmp_path, "inbox-triage.yaml", CONTINUOUS_SPEC)
    result = CliRunner().invoke(cli, ["jobs", "import", "--apply", str(good)])
    assert result.exit_code != 0
    assert "--apply is not available yet" in result.output


def test_cli_import_reports_bad_spec_and_exits_nonzero(tmp_path: Path) -> None:
    bad = _write(tmp_path, "bad.yaml", "interval: 5m\n")
    good = _write(tmp_path, "inbox-triage.yaml", CONTINUOUS_SPEC)
    result = CliRunner().invoke(cli, ["jobs", "import", str(bad), str(good)])
    assert result.exit_code == 1
    assert "bad.yaml" in result.output and "prompt" in result.output
    assert '"name": "inbox-triage"' in result.output  # the good spec is still shown
