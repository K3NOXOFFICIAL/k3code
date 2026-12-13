"""k3jobs spec importer: parse + map only (no store writes)."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_helpers import FakeRunner, clock, make_db
from k3code.automation.jobs import JobManager
from k3code.automation.jobs_import import JobSpec, SpecError, apply_spec, parse_k3jobs_spec, to_job_row
from k3code.automation.store import AutomationDB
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


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def _stored(home: Path) -> list[dict]:
    db = AutomationDB(home / "automation.db")
    try:
        return db.list_agent_jobs()
    finally:
        db.close()


def _apply(*paths: Path):
    return CliRunner().invoke(cli, ["jobs", "import", "--apply", *map(str, paths)])


def test_apply_stores_paused_jobs_with_the_mapped_fields(tmp_path: Path, home: Path) -> None:
    result = _apply(_write(tmp_path, "docs-tidy.yaml", INTERVAL_SPEC), _write(tmp_path, "inbox.yaml", CONTINUOUS_SPEC))
    assert result.exit_code == 0, result.output
    assert result.output.strip().splitlines()[-1] == "imported 2, skipped 0"
    rows = {r["name"]: r for r in _stored(home)}
    tidy = rows["docs-tidy"]
    assert (tidy["state"], tidy["stop_reason"], tidy["session_id"]) == ("paused", "imported", "")
    assert (tidy["mode"], tidy["interval"], tidy["forever"], tidy["cwd"], tidy["model"]) == (
        "interval",
        "85m",
        1,
        "/tmp/work/docs-tidy",
        "auto/free",
    )
    assert tidy["prompt"] == "Tidy the docs folder, one small fix per cycle.\n" and tidy["permission_mode"] == "auto"
    inbox = rows["inbox"]
    assert (inbox["mode"], inbox["interval"], inbox["model"], inbox["allow"]) == (
        "continuous",
        None,
        "cheap",
        ["Bash(git status)"],
    )


def test_apply_keeps_every_warning_in_last_result_and_the_log(tmp_path: Path, home: Path) -> None:
    assert _apply(_write(tmp_path, "docs-tidy.yaml", INTERVAL_SPEC)).exit_code == 0
    job = _stored(home)[0]
    for needle in ("allowed_paths", "guards", "hardline", "k3jobs/docs-tidy", "KILL", "max_cycles_per_day: 8"):
        assert needle in job["last_result"], needle
    log = (home / "jobs" / f"{job['id']}.log").read_text(encoding="utf-8")
    assert "allowed_paths" in log and "KILL" in log and "imported" in log


def test_apply_skips_a_name_collision_and_never_overwrites(tmp_path: Path, home: Path) -> None:
    spec = _write(tmp_path, "inbox.yaml", CONTINUOUS_SPEC)
    assert _apply(spec).exit_code == 0
    first = _stored(home)[0]
    changed = _write(tmp_path, "inbox2.yaml", CONTINUOUS_SPEC.replace("model: cheap", "model: other") + "name: inbox\n")
    result = _apply(changed)
    assert result.exit_code == 0, result.output
    assert "skipped inbox" in result.output and result.output.strip().splitlines()[-1] == "imported 0, skipped 1"
    assert _stored(home) == [first]


def test_dry_run_writes_nothing(tmp_path: Path, home: Path) -> None:
    result = CliRunner().invoke(cli, ["jobs", "import", str(_write(tmp_path, "inbox.yaml", CONTINUOUS_SPEC))])
    assert result.exit_code == 0, result.output
    assert not (home / "automation.db").exists()
    assert "imported" not in result.output.replace("imported 0", "")


def test_apply_reports_a_bad_spec_and_still_imports_the_rest(tmp_path: Path, home: Path) -> None:
    bad = _write(tmp_path, "bad.yaml", "interval: 5m\n")
    broken_interval = _write(tmp_path, "slow.yaml", "prompt: p\ninterval: every blue moon\n")
    good = _write(tmp_path, "inbox.yaml", CONTINUOUS_SPEC)
    result = _apply(bad, broken_interval, good)
    assert result.exit_code == 1
    assert "bad.yaml" in result.output and "prompt" in result.output and "slow.yaml: error" in result.output
    assert result.output.strip().splitlines()[-1] == "imported 1, skipped 0"
    assert [r["name"] for r in _stored(home)] == ["inbox"]


def test_import_never_starts_a_tick(tmp_path: Path) -> None:
    runner = FakeRunner()
    manager = JobManager(make_db(tmp_path), runner, clock())
    done, _ = apply_spec(manager, parse_k3jobs_spec(_write(tmp_path, "inbox.yaml", CONTINUOUS_SPEC)))
    assert done and runner.prompts == [] and manager._tasks == {}
    with pytest.raises(ValueError, match="no session"):
        manager.start("inbox")  # only /jobs resume, which creates the session first, may start it


def test_cli_import_reports_bad_spec_and_exits_nonzero(tmp_path: Path) -> None:
    bad = _write(tmp_path, "bad.yaml", "interval: 5m\n")
    good = _write(tmp_path, "inbox-triage.yaml", CONTINUOUS_SPEC)
    result = CliRunner().invoke(cli, ["jobs", "import", str(bad), str(good)])
    assert result.exit_code == 1
    assert "bad.yaml" in result.output and "prompt" in result.output
    assert '"name": "inbox-triage"' in result.output  # the good spec is still shown


def test_import_never_upgrades_a_job_to_yolo(tmp_path: Path, home: Path) -> None:
    spec = "name: wild\nprompt: do it\npermission_mode: yolo\nyolo_ok: true\n"
    result = _apply(_write(tmp_path, "wild.yaml", spec))
    assert result.exit_code != 0 and "yolo_ok" in result.output
    assert _stored(home) == []
