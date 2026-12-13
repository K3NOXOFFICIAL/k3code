"""k3jobs spec importer: both dialects, the guard report, --apply and the inert start of guarded jobs."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_helpers import FakeRunner, clock, make_db
from k3code.automation.jobs import GUARDS_UNAVAILABLE, JobManager
from k3code.automation.jobs_import import (
    APPROXIMATE,
    CONVERT,
    EXACT,
    NOT_REPRESENTABLE,
    REFUSE,
    WARN,
    JobSpec,
    SpecError,
    apply_engine_spec,
    apply_spec,
    detect_dialect,
    load_spec_data,
    parse_accept,
    parse_engine_spec,
    parse_k3jobs_spec,
    to_job_row,
)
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
    for needle in ("guards", "hardline", "k3jobs/docs-tidy", "KILL", "max_cycles_per_day: 8"):
        assert needle in job["last_result"], needle
    log = (home / "jobs" / f"{job['id']}.log").read_text(encoding="utf-8")
    assert "hardline" in log and "KILL" in log and "imported" in log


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


# ── engine dialect (goal/tasks/precheck/gate/...): guarded, inert jobs ──

ENGINE_SPEC = """\
name: notes-tidy
workdir: /srv/example/notes-repo
branch_base: main
description: "Tidies the notes repository, one small fix per cycle"
goal: >
  Keep the notes repository tidy. Use web search to check a fact when needed.
tasks:
  - "Fix one broken link in notes/."
gate: "python3 -m unittest discover -s tests -q && python3 bin/check.py"
precheck: "python3 bin/ready.py"
models: ["route/alpha", "route/beta"]
interval: 30m
cycle_timeout: 25m
max_cycles_per_day: 12
allowed_paths: ["notes/**", TASKS.md]
"""

HOST_GATE_SPEC = ENGINE_SPEC.replace("name: notes-tidy", "name: tools-gate").replace(
    'gate: "python3 -m unittest discover -s tests -q && python3 bin/check.py"',
    'gate: "cd core && /opt/example-tools/bin/python -m pytest -q"',
)
NETWORK_SPEC = ENGINE_SPEC.replace("name: notes-tidy", "name: cloud-sorter").replace(
    "Tidies the notes repository", "Sorts the Nextcloud inbox"
)


def _ratings(spec) -> dict[str, tuple[str, str]]:
    return {r.guard: (r.fidelity, r.action) for r in spec.ratings}


def test_engine_spec_rates_every_guard_as_the_design_maps_it(tmp_path: Path) -> None:
    spec = parse_engine_spec(_write(tmp_path, "notes-tidy.yaml", ENGINE_SPEC))
    assert spec.refusals == ()
    assert _ratings(spec) == {
        "name": (EXACT, CONVERT),
        "workdir": (APPROXIMATE, CONVERT),
        "branch_base": (EXACT, CONVERT),
        "description": (EXACT, CONVERT),
        "goal": (EXACT, CONVERT),
        "tasks": (APPROXIMATE, WARN),
        "precheck": (EXACT, CONVERT),
        "gate": (EXACT, CONVERT),
        "models": (APPROXIMATE, WARN),
        "interval": (EXACT, CONVERT),
        "cycle_timeout": (NOT_REPRESENTABLE, CONVERT),
        "max_cycles_per_day": (NOT_REPRESENTABLE, CONVERT),
        "allowed_paths": (APPROXIMATE, CONVERT),
        "network": (EXACT, CONVERT),  # the agent's web search runs in the daemon, not in the job's sandbox
    }
    assert (spec.interval, spec.model) == ("30m", "route/alpha")
    g = spec.guards
    assert (g["cycle_timeout_s"], g["max_cycles_per_day"], g["branch_base"]) == (1500, 12, "main")
    assert g["models"] == ["route/alpha", "route/beta"] and g["allowed_paths"] == ["notes/**", "TASKS.md"]
    assert (g["network"], g["host_exec"], g["accepted"]) == (False, False, [])
    assert "GOAL: Keep the notes repository tidy." in spec.prompt
    assert "YOUR TASK:\nFix one broken link in notes/." in spec.prompt and "  - notes/**" in spec.prompt
    assert any("job-notes-tidy: [route/alpha, route/beta]" in s for s in spec.snippets)


def test_engine_dialect_is_detected_only_without_a_prompt(tmp_path: Path) -> None:
    assert detect_dialect(load_spec_data(_write(tmp_path, "a.yaml", ENGINE_SPEC))[0]) == "engine"
    assert detect_dialect(load_spec_data(_write(tmp_path, "b.yaml", INTERVAL_SPEC))[0]) == "prompt"
    with pytest.raises(SpecError, match="missing goal"):
        parse_engine_spec("name: x\nworkdir: /srv/example/x\n")


def test_a_gate_outside_the_clone_is_refused_unless_host_exec_is_accepted(tmp_path: Path) -> None:
    path = _write(tmp_path, "tools-gate.yaml", HOST_GATE_SPEC)
    refused = parse_engine_spec(path)
    assert [(r.guard, r.fidelity, r.accept) for r in refused.refusals] == [("gate", NOT_REPRESENTABLE, "host-exec")]
    assert "/opt/example-tools/bin/python" in refused.verdict() and "--accept host-exec" in refused.verdict()
    assert parse_engine_spec(path, accept=parse_accept(["other-job:host-exec"])).refusals  # names another job
    for accept in (["host-exec"], ["tools-gate:host-exec"]):
        ok = parse_engine_spec(path, accept=parse_accept(accept))
        assert ok.refusals == () and ok.guards["host_exec"] is True and ok.guards["accepted"] == ["host-exec"]


def test_network_need_is_refused_and_cannot_be_accepted(tmp_path: Path) -> None:
    spec = parse_engine_spec(_write(tmp_path, "cloud-sorter.yaml", NETWORK_SPEC), accept=parse_accept(["host-exec"]))
    [refusal] = spec.refusals
    assert refusal.guard == "network" and refusal.accept == "" and "Nextcloud" in refusal.detail
    assert "no --accept for this" in spec.verdict()


@pytest.mark.parametrize(
    ("change", "guard"),
    [
        (("python3 bin/ready.py", 'export API_TOKEN=\\"$(cat creds)\\"; python3 bin/ready.py'), "precheck"),
        (("route/beta", "route/claude-small"), "models"),
        (("workdir: /srv/example/notes-repo", "workdir: /etc/example"), "workdir"),
        (("workdir: /srv/example/notes-repo", "workdir: relative/repo"), "workdir"),
        (("interval: 30m", "interval: 30m\nprovider: claude-cli"), "provider"),
        (("gate: ", "precheck_note: x\ngate: "), None),  # an unknown key is a warning, never a refusal
    ],
)
def test_guards_that_cannot_be_represented_refuse_the_spec(tmp_path: Path, change, guard) -> None:
    spec = parse_engine_spec(_write(tmp_path, "notes-tidy.yaml", ENGINE_SPEC.replace(*change)))
    assert [r.guard for r in spec.refusals] == ([guard] if guard else [])
    assert all(r.action == REFUSE for r in spec.refusals)


def test_a_workdir_that_exists_must_be_a_git_repository(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    text = ENGINE_SPEC.replace("/srv/example/notes-repo", str(repo))
    assert [r.guard for r in parse_engine_spec(_write(tmp_path, "notes-tidy.yaml", text)).refusals] == ["workdir"]
    (repo / ".git").mkdir()
    assert parse_engine_spec(_write(tmp_path, "notes-tidy.yaml", text)).refusals == ()


def test_parse_accept_grammar() -> None:
    assert parse_accept(["host-exec", "job-a:host-exec,job-b:host-exec"]) == {
        "*": {"host-exec"},
        "job-a": {"host-exec"},
        "job-b": {"host-exec"},
    }
    for bad in ("net", "job-a:net", "bash-unconfined"):
        with pytest.raises(ValueError, match="only host-exec"):
            parse_accept([bad])


def test_cli_engine_dry_run_reports_every_spec_and_stores_nothing(tmp_path: Path, home: Path) -> None:
    clean = _write(tmp_path, "notes-tidy.yaml", ENGINE_SPEC)
    network = _write(tmp_path, "cloud-sorter.yaml", NETWORK_SPEC)
    result = CliRunner().invoke(cli, ["jobs", "import", str(clean), str(network)])
    assert result.exit_code == 1, result.output  # a refused spec fails the run, like a bad one
    assert "missing prompt" not in result.output
    assert "engine spec notes-tidy" in result.output and "engine spec cloud-sorter" in result.output
    assert "verdict: OK" in result.output and "verdict: REFUSED, not stored: network" in result.output
    assert "cycle_timeout       NOT REPRESENTABLE" in result.output
    assert not (home / "automation.db").exists()


def test_cli_apply_stores_accepted_engine_specs_paused_with_their_guards(tmp_path: Path, home: Path) -> None:
    specs = [
        _write(tmp_path, "notes-tidy.yaml", ENGINE_SPEC + "permission_mode: yolo\nyolo_ok: true\n"),
        _write(tmp_path, "tools-gate.yaml", HOST_GATE_SPEC),
        _write(tmp_path, "cloud-sorter.yaml", NETWORK_SPEC),
    ]
    result = CliRunner().invoke(
        cli, ["jobs", "import", "--apply", "--accept", "tools-gate:host-exec", *map(str, specs)]
    )
    assert result.exit_code == 1, result.output
    assert result.output.strip().splitlines()[-1] == "imported 2, skipped 0, refused 1"
    rows = {r["name"]: r for r in _stored(home)}
    assert sorted(rows) == ["notes-tidy", "tools-gate"]  # the refused spec is never stored
    for row in rows.values():
        assert (row["state"], row["stop_reason"], row["session_id"]) == ("paused", "imported", "")
        assert (row["permission_mode"], row["yolo_ok"], row["session_policy"]) == ("auto", 0, "fresh")
        assert (row["mode"], row["forever"]) == ("interval", 1)
    tidy, tools = rows["notes-tidy"], rows["tools-gate"]
    assert tidy["description"] == "Tidies the notes repository, one small fix per cycle"
    assert tidy["guards"]["gate"].startswith("python3 -m unittest") and tidy["guards"]["host_exec"] is False
    assert tools["guards"]["host_exec"] is True and tools["guards"]["accepted"] == ["host-exec"]
    assert "gate: NOT REPRESENTABLE, refuse (accepted)" not in tools["last_result"]
    assert "gate: NOT REPRESENTABLE, convert (accepted)" in tools["last_result"]
    assert "yolo_ok: ignored" in tidy["last_result"]


def test_cli_rejects_an_accept_value_it_cannot_honour(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli, ["jobs", "import", "--accept", "net", str(_write(tmp_path, "a.yaml", ENGINE_SPEC))]
    )
    assert result.exit_code == 2 and "only host-exec" in result.output


def test_a_guarded_job_never_starts_or_resumes(tmp_path: Path) -> None:
    runner = FakeRunner()
    manager = JobManager(make_db(tmp_path), runner, clock())
    done, message = apply_engine_spec(manager, parse_engine_spec(_write(tmp_path, "notes-tidy.yaml", ENGINE_SPEC)))
    assert done and GUARDS_UNAVAILABLE in message
    manager.db.update_agent_job(manager.get("notes-tidy")["id"], session_id="s1")  # even with a session
    for act in (manager.start, manager.resume):
        with pytest.raises(ValueError, match=GUARDS_UNAVAILABLE):
            act("notes-tidy")
    assert manager.get("notes-tidy")["state"] == "paused" and runner.prompts == [] and manager._tasks == {}


async def test_a_guarded_row_made_active_is_paused_and_never_ticked(tmp_path: Path) -> None:
    runner = FakeRunner()
    manager = JobManager(make_db(tmp_path), runner, clock())
    apply_engine_spec(manager, parse_engine_spec(_write(tmp_path, "notes-tidy.yaml", ENGINE_SPEC)))
    job_id = manager.get("notes-tidy")["id"]
    manager.db.update_agent_job(job_id, state="active", session_id="s1", next_run_at=0)  # any path that bypasses start
    assert manager.resume_all() == 1
    for _ in range(50):
        await asyncio.sleep(0)
    row = manager.get(job_id)
    assert (row["state"], row["stop_reason"]) == ("paused", GUARDS_UNAVAILABLE) and runner.prompts == []
    await manager.close()


def test_only_an_imported_job_carries_guards(tmp_path: Path) -> None:
    manager = JobManager(make_db(tmp_path), FakeRunner(), clock())
    with pytest.raises(ValueError, match="only an imported job"):
        manager.create(session_id="s", prompt="p", name="x", guards={"gate": "true"})
    assert manager.list() == []


# ── malformed and hostile specs (review findings) ──


@pytest.mark.parametrize("dialect", ["auto", "prompt"])
def test_a_prompt_spec_with_engine_guards_is_refused_not_stored_unguarded(
    tmp_path: Path, home: Path, dialect: str
) -> None:
    mixed = (
        "name: mixed\nprompt: do work\nworkdir: /srv/example/repo\ngate: /opt/x/bin/python -m pytest\ninterval: 30m\n"
    )
    with pytest.raises(SpecError, match="engine field.*gate.*workdir"):
        parse_k3jobs_spec(mixed)
    for extra in ("precheck: true", "allowed_paths: [notes/**]", "goal: g", "branch_base: main"):
        with pytest.raises(SpecError, match="engine field"):
            parse_k3jobs_spec(f"name: m\nprompt: p\n{extra}\n")
    result = CliRunner().invoke(
        cli, ["jobs", "import", "--apply", "--dialect", dialect, str(_write(tmp_path, "mixed.yaml", mixed))]
    )
    assert result.exit_code == 1 and "engine field" in result.output, result.output
    assert _stored(home) == []


@pytest.mark.parametrize(
    "name", ["../../../etc/cron.d/x", "a\nb; touch x", "a/b", "Upper", ".hidden", "a..b", "x" * 65]
)
def test_an_engine_job_name_that_is_not_a_safe_path_segment_is_an_error(name: str) -> None:
    text = ENGINE_SPEC.replace("name: notes-tidy", "name: " + json.dumps(name))
    with pytest.raises(SpecError, match="name"):
        parse_engine_spec(text)


def test_real_style_engine_names_pass() -> None:
    for name in ("notes-tidy", "k3x-improver", "lab_2"):
        assert parse_engine_spec(ENGINE_SPEC.replace("name: notes-tidy", f"name: {name}")).name == name


@pytest.mark.parametrize("value", [".inf", "-.inf", ".nan", "1.0e+400", "'" + "9" * 400 + "s'"])
def test_a_non_finite_cycle_timeout_falls_back_to_the_default(value: str) -> None:
    spec = parse_engine_spec(ENGINE_SPEC.replace("cycle_timeout: 25m", f"cycle_timeout: {value}"))
    assert spec.guards["cycle_timeout_s"] == 1500


@pytest.mark.parametrize("value", ["!!binary aGk=", "2026-01-01", "{a: {b: 1}}", "[1, 2]"])
def test_an_idle_backoff_that_is_not_a_scalar_or_flat_mapping_is_dropped(value: str) -> None:
    spec = parse_engine_spec(ENGINE_SPEC + f"idle_backoff: {value}\n")
    assert spec.guards["idle_backoff"] is None and any("idle_backoff" in w for w in spec.warnings)
    json.dumps(spec.guards)  # what --apply stores
    kept = parse_engine_spec(ENGINE_SPEC + "idle_backoff: {max_factor: 8, dwell: 2}\n")
    assert kept.guards["idle_backoff"] == {"max_factor": 8, "dwell": 2}


def test_one_bad_spec_never_stops_the_batch(tmp_path: Path, home: Path) -> None:
    inf = _write(tmp_path, "inf.yaml", ENGINE_SPEC.replace("cycle_timeout: 25m", "cycle_timeout: .inf"))
    deep = _write(tmp_path, "deep.yaml", "name: deep\ngoal: " + "[" * 5000 + "]" * 5000 + "\n")
    ok = _write(tmp_path, "inbox.yaml", CONTINUOUS_SPEC)
    result = CliRunner().invoke(cli, ["jobs", "import", "--apply", str(inf), str(deep), str(ok)])
    assert "deep.yaml: error" in result.output, result.output
    assert sorted(r["name"] for r in _stored(home)) == ["inbox", "notes-tidy"]


def _alias_bomb(levels: int, width: int) -> str:
    lines = ["a0: &a0 [" + ", ".join(["x"] * width) + "]"]
    for i in range(1, levels):
        lines.append(f"a{i}: &a{i} [" + ", ".join([f"*a{i - 1}"] * width) + "]")
    return "\n".join(lines) + "\n"


def test_yaml_aliases_are_refused_before_anything_expands_them() -> None:
    bomb = _alias_bomb(6, 10)  # 10^6 leaves once expanded
    engine = "name: bomb\nworkdir: /srv/example/r\ngoal: g\n" + bomb + "description: *a5\ngate: *a5\ntasks: *a5\n"
    with pytest.raises(SpecError, match="alias"):
        parse_engine_spec(engine)
    with pytest.raises(SpecError, match="alias"):
        parse_k3jobs_spec("name: bomb\nprompt: p\n" + bomb + "model: *a5\n")


def test_a_spec_over_the_size_cap_is_an_error(tmp_path: Path) -> None:
    big = _write(tmp_path, "big.yaml", ENGINE_SPEC + "# " + "x" * (300 * 1024) + "\n")
    with pytest.raises(SpecError, match="KiB"):
        parse_engine_spec(big)


@pytest.mark.parametrize(
    ("change", "guard"),
    [
        (("interval: 30m", "interval: 30m\nprovider: [claude-cli]"), "provider"),
        (('precheck: "python3 bin/ready.py"', "precheck: {a: /etc/passwd}"), "precheck"),
        (('gate: "python3 -m unittest discover -s tests -q && python3 bin/check.py"', "gate: [make, test]"), "gate"),
        (("workdir: /srv/example/notes-repo", "workdir: [/srv/example/notes-repo]"), "workdir"),
        (("branch_base: main", "branch_base: {x: 1}"), "branch_base"),
    ],
)
def test_a_command_or_path_field_that_is_not_a_string_is_refused(tmp_path: Path, change, guard) -> None:
    spec = parse_engine_spec(ENGINE_SPEC.replace(*change))
    assert [r.guard for r in spec.refusals] == [guard]
    assert "{'a'" not in str(spec.guards) and "['make'" not in str(spec.guards)


@pytest.mark.parametrize(
    "workdir", ["/nonexistent/../etc", "/srv/example/../../usr/lib", "/srv/example/live-app", "/srv/example/live-app/x"]
)
def test_a_workdir_is_normalised_and_checked_against_the_deny_list(workdir: str) -> None:
    text = ENGINE_SPEC.replace("/srv/example/notes-repo", workdir)
    spec = parse_engine_spec(text, deny_workdirs=[Path("/srv/example/live-app")])
    assert [r.guard for r in spec.refusals] == ["workdir"]
    assert parse_engine_spec(ENGINE_SPEC, deny_workdirs=[Path("/srv/example/live-app")]).refusals == ()


def test_the_cli_reads_the_workdir_deny_list_from_the_config(tmp_path: Path, home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("jobs:\n  deny_workdirs: [/srv/example/notes-repo]\n", encoding="utf-8")
    result = CliRunner().invoke(cli, ["jobs", "import", str(_write(tmp_path, "notes-tidy.yaml", ENGINE_SPEC))])
    assert result.exit_code == 1 and "verdict: REFUSED, not stored: workdir" in result.output, result.output


@pytest.mark.parametrize("gate", ["cat${IFS}/etc/shadow", "cd ..;ls", "cd ..&&ls", "(cd ..)"])
def test_shell_forms_that_reach_outside_the_clone_are_not_rated_clone_local(gate: str) -> None:
    spec = parse_engine_spec(
        ENGINE_SPEC.replace('"python3 -m unittest discover -s tests -q && python3 bin/check.py"', json.dumps(gate))
    )
    assert [(r.guard, r.accept) for r in spec.refusals] == [("gate", "host-exec")]


def test_the_dry_run_says_an_existing_name_would_be_skipped(tmp_path: Path, home: Path) -> None:
    engine = _write(tmp_path, "notes-tidy.yaml", ENGINE_SPEC)
    plain = _write(tmp_path, "inbox.yaml", CONTINUOUS_SPEC)
    assert _apply(engine, plain).exit_code == 0
    before = (home / "automation.db").read_bytes()
    result = CliRunner().invoke(cli, ["jobs", "import", str(engine), str(plain)])
    assert result.exit_code == 0, result.output
    assert "verdict: SKIPPED on --apply: a job named notes-tidy already exists" in result.output
    assert "OK: stored paused" not in result.output
    assert "--apply skips it: a job named inbox already exists" in result.output
    assert (home / "automation.db").read_bytes() == before
