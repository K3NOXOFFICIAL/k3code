"""/jobs: the command line parser, and the command against a gateway with a JobManager on fake clock and runner."""

from __future__ import annotations

import asyncio
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_helpers import clock, make_db
from k3code.automation.jobs import JobManager
from k3code.commands.jobs import JobsUsageError, parse_bg, parse_create
from test_autonomy_gateway import call, make, start

NO_GATE = {"autonomy": {"plan_first": False, "proposals": False}}


def test_tail_lines_reads_only_the_end_of_a_large_log(tmp_path):
    """/jobs logs must not read a whole, unbounded job log: the last N lines are read from the file's end in chunks."""
    from k3code.commands.jobs import _tail_lines

    big = tmp_path / "big.log"
    with big.open("w") as f:
        for i in range(100_000):
            f.write(f"line {i}\n")
    assert _tail_lines(big, 3) == ["line 99997", "line 99998", "line 99999"]
    small = tmp_path / "small.log"
    small.write_text("a\nb\nc\n")
    assert _tail_lines(small, 2) == ["b", "c"]
    assert _tail_lines(small, 10) == ["a", "b", "c"]
    empty = tmp_path / "empty.log"
    empty.write_text("")
    assert _tail_lines(empty, 5) == []


def parse(line: str):
    return parse_create(shlex.split(line))


# ── parser ──


def test_no_interval_is_continuous_and_the_defaults_hold():
    spec = parse("write the docs")
    assert spec.interval is None and spec.mode == "auto" and spec.forever is False
    assert spec.prompt == "write the docs" and spec.budget_per == "job" and spec.allow == [] and spec.deny == []


def test_flags_before_the_prompt_quotes_and_equals_form():
    spec = parse(
        "--name nightly --interval 5m --budget-usd=1.5 --max-tokens 9000 --budget-per day --cwd /w --model m1 "
        '--mode accept-edits --allow "Bash(git status)" --allow Read "fix the build" --now'
    )
    assert (spec.name, spec.interval, spec.budget_usd, spec.max_tokens, spec.budget_per) == (
        "nightly",
        "5m",
        1.5,
        9000,
        "day",
    )
    assert (spec.cwd, spec.model, spec.mode) == ("/w", "m1", "accept-edits")
    assert spec.allow == ["Bash(git status)", "Read"]
    assert spec.prompt == "fix the build --now"  # everything after the flags is the prompt, even a flag-looking word


def test_double_dash_ends_the_flags_and_a_cron_interval_may_be_quoted():
    spec = parse('--interval "daily 09:00" -- --forever is the prompt')
    assert spec.interval == "daily 09:00" and spec.forever is False and spec.prompt == "--forever is the prompt"


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("--forever", "needs a prompt"),
        ("--bogus x do it", "unknown flag '--bogus'"),
        ("--interval", "needs a value"),
        ("--mode wild do it", "--mode must be one of"),
        ("--mode yolo do it", "--yolo-ok"),
        ("--allow Read do it", "--allow only works with"),
        ("--mode yolo --yolo-ok --deny Read do it", "--deny only works with --mode auto"),
        ("--mode accept-edits --deny Read do it", "--deny only works with --mode auto"),
        ("--budget-per week --budget-usd 1 do it", "--budget-per must be one of"),
        ("--max-turns two do it", "--max-turns needs a whole number"),
        ("--budget-usd lots do it", "--budget-usd needs a number"),
        ("--forever --max-turns 3 do it", "exclude each other"),
        ("--mode yolo do it", "or use --yolo"),
        ("--yolo --mode auto do it", "--yolo and --mode auto exclude each other"),
        ("do it --yolo", "flags must come before the prompt: found '--yolo' after it"),
        ("--name n do it --interval=5m", "found '--interval' after it"),
        ("do it --mode yolo --yolo-ok", "found '--mode' after it"),
    ],
)
def test_invalid_command_lines_are_rejected_with_a_clear_message(line, message):
    with pytest.raises(JobsUsageError, match=message):
        parse(line)


def test_valid_permission_combinations():
    assert parse("--mode auto --deny Read do it").deny == ["Read"]
    assert parse("--mode yolo --yolo-ok --allow Read do it").mode == "yolo"
    assert parse("--mode accept-edits --allow Read do it").allow == ["Read"]
    for line in ("--yolo do it", "--yolo --mode yolo do it", "--yolo --allow Read do it"):
        spec = parse(line)
        assert (spec.mode, spec.yolo_ok, spec.prompt) == ("yolo", True, "do it")


def test_a_flag_after_the_prompt_is_prompt_text_only_after_double_dash_or_when_unknown():
    assert parse("-- explain --yolo and --interval").prompt == "explain --yolo and --interval"
    assert parse("fix the build --now --verbose").prompt == "fix the build --now --verbose"


def test_bg_takes_the_yolo_flag():
    spec, ref = parse_bg(["--yolo"])
    assert (spec.mode, spec.yolo_ok, ref) == ("yolo", True, "")


# ── the command ──


class BlockedRunner:
    """Every tick waits forever: the job stays active while the test looks at it."""

    def __init__(self):
        self.prompts = []

    async def run_prompt(self, prompt, **kw):
        self.prompts.append((prompt, kw))
        await asyncio.Event().wait()


async def gateway(tmp_path, monkeypatch, *, daemon: bool):
    server = make(tmp_path, monkeypatch, [], **NO_GATE)
    await start(server, tmp_path)
    c = clock()
    manager = JobManager(make_db(tmp_path), BlockedRunner(), c)
    server.automation = SimpleNamespace(agent_jobs=manager, counts=dict)
    if daemon:
        server.socket_path = tmp_path / "gateway.sock"
    return server, manager, c


async def jobs(server, line: str) -> str:
    return (await call(server, "slash.exec", {"command": f"jobs {line}".strip()}))["output"]


async def test_create_makes_a_job_session_and_stop_pause_resume_rm_follow(tmp_path, monkeypatch):
    server, m, c = await gateway(tmp_path, monkeypatch, daemon=True)
    out = await jobs(
        server, "create --name nightly --interval 5m --model m-x --allow 'Read(*)' --mode accept-edits keep it tidy"
    )
    row = m.get("nightly")
    assert "nightly" in out and "/jobs stop nightly" in out and row["interval"] == "5m"
    assert row["allow"] == ["Read(*)"] and row["permission_mode"] == "accept-edits" and row["model"] == "m-x"
    job_session = server.live[row["session_id"]]
    assert job_session.stored.meta["origin"] == "job" and job_session.stored.model == "m-x"
    assert job_session.stored.cwd == str(tmp_path)
    assert row["session_id"] != server.session.session_id
    assert "pause" in await jobs(server, "pause nightly") and m.get("nightly")["state"] == "paused"
    assert "active" in await jobs(server, "resume nigh")  # a unique prefix is enough
    assert m.get("nightly")["state"] == "active"
    assert "stopped" in await jobs(server, "stop nightly") and m.get("nightly")["state"] == "stopped"
    assert "Removed job nightly" in await jobs(server, "rm nightly")
    assert m.list() == []
    assert (await jobs(server, "")) == "No jobs."
    await m.close()


async def test_resume_of_a_stopped_task_job_starts_it_again(tmp_path, monkeypatch):
    """A stopped task job must be started again by /jobs resume, as the agent view's restart does: jobs.resume only
    restarts a paused job and leaves a stopped one stopped."""
    server, m, c = await gateway(tmp_path, monkeypatch, daemon=True)
    origin = server.session
    live = server.create_job_session(origin, prompt="keep going", cwd=str(tmp_path))
    job = m.create(
        session_id=live.session_id,
        prompt="keep going",
        name="taskjob",
        task="keep going",
        forever=True,
        mode="continuous",
        permission_mode="auto",
        cwd=str(tmp_path),
    )
    assert job["task"]  # a task job
    await jobs(server, "stop taskjob")
    assert m.get("taskjob")["state"] == "stopped"
    kill = m.kill_path(job["id"])
    kill.parent.mkdir(parents=True, exist_ok=True)
    kill.touch()  # it would stop the job again on its first tick
    out = await jobs(server, "resume taskjob")
    assert "stays stopped: its KILL file is still there" in out and m.get("taskjob")["state"] == "stopped"
    assert live.stored.meta.get("held") is True  # still stopped, so its session is still held
    kill.unlink()
    out = await jobs(server, "resume taskjob")
    assert "active" in out and m.get("taskjob")["state"] == "active"
    await m.close()


async def test_stop_a_task_job_ends_its_sessions_running_turn(tmp_path, monkeypatch):
    """A task job's session is the task itself: /jobs stop must end its running turn now, as the agent view's stop
    does. jobs.stop alone cancels the tick but leaves the turn running."""
    server, m, c = await gateway(tmp_path, monkeypatch, daemon=True)
    origin = server.session
    live = server.create_job_session(origin, prompt="keep going", cwd=str(tmp_path))
    live.streaming = True  # the task's turn is running
    job = m.create(
        session_id=live.session_id,
        prompt="keep going",
        name="taskjob",
        task="keep going",
        forever=True,
        mode="continuous",
        permission_mode="auto",
        cwd=str(tmp_path),
    )
    assert job["task"]  # a task job
    out = await jobs(server, "stop taskjob")
    assert "stopped" in out and m.get("taskjob")["state"] == "stopped"
    assert live.stored.meta.get("held") is True  # the session is held: its turn is stopped
    await m.close()


async def test_stop_a_done_task_job_leaves_its_session_alone(tmp_path, monkeypatch):
    """A done task has nothing to stop: holding its session would mark a finished task as stopped by the user."""
    server, m, c = await gateway(tmp_path, monkeypatch, daemon=True)
    live = server.create_job_session(server.session, prompt="keep going", cwd=str(tmp_path))
    job = m.create(
        session_id=live.session_id,
        prompt="keep going",
        name="taskjob",
        task="keep going",
        forever=True,
        mode="continuous",
        permission_mode="auto",
        cwd=str(tmp_path),
    )
    m.db.update_agent_job(job["id"], state="done")
    out = await jobs(server, "stop taskjob")
    assert "is now done" in out and m.get("taskjob")["state"] == "done"
    assert "held" not in live.stored.meta
    await m.close()


async def test_forever_prints_the_guards_and_a_deny_list_is_stored(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    out = await jobs(server, "create --forever --budget-usd 2 --budget-per day --deny 'Bash(rm *)' work all night")
    assert "--forever" in out and "loop guard" in out and "$2 per day" in out
    assert m.list()[0]["deny"] == ["Bash(rm *)"] and m.list()[0]["forever"] == 1 and m.list()[0]["mode"] == "continuous"
    await m.close()


async def test_a_rejected_job_leaves_no_session_behind(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    before = set(server.live)
    out = await jobs(server, "create --interval nonsense do it")
    assert "/jobs create:" in out and m.list() == [] and set(server.live) == before
    assert "needs a prompt" in await jobs(server, "create --forever")
    await m.close()


async def test_list_status_logs_and_ambiguous_refs(tmp_path, monkeypatch):
    server, m, c = await gateway(tmp_path, monkeypatch, daemon=True)
    await jobs(server, "create --name alpha one")
    await jobs(server, "create --name alps two")
    table = await jobs(server, "list")
    assert table.splitlines()[0].split() == ["name", "state", "mode", "perms", "ticks", "last", "tick", "spent"]
    assert "alpha" in table and "alps" in table and "continuous" in table and "$0.00" in table and " auto " in table
    amb = await jobs(server, "status al")
    assert "ambiguous" in amb and "alpha" in amb and "alps" in amb
    assert "No job matches 'zzz'" in await jobs(server, "stop zzz")
    assert "needs a job" in await jobs(server, "stop")
    detail = await jobs(server, "status alpha")
    assert "alpha" in detail and "continuous" in detail and "prompt: one" in detail
    log = await jobs(server, "logs -n 1 alpha")
    assert len(log.splitlines()) == 1 and "created continuous job 'alpha'" in log
    assert "created continuous job 'alps'" in await jobs(server, "logs alps")
    await m.close()


async def test_unknown_subcommands_are_named(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    assert "Unknown /jobs subcommand" in await jobs(server, "frobnicate")
    await m.close()


async def test_without_a_daemon_the_job_runs_here_with_a_warning(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=False)
    seen = []

    async def no_daemon(command, **kw):
        seen.append(command)
        raise FileNotFoundError("gateway.sock")

    monkeypatch.setattr("k3code.daemon.slash_via_daemon", no_daemon)
    out = await jobs(server, "create --name solo do it")
    assert "no k3code daemon is running" in out and "Job solo" in out and m.get("solo")["state"] == "active"
    assert seen and seen[0].startswith("jobs create --cwd ") and "do it" in seen[0]
    await m.close()


async def test_with_a_daemon_the_command_is_forwarded_and_nothing_runs_here(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=False)
    seen = []

    async def daemon(command, **kw):
        seen.append((command, kw))
        return "Job remote (abc12345) started"

    monkeypatch.setattr("k3code.daemon.slash_via_daemon", daemon)
    out = await jobs(server, "create --model mine --name remote do it")
    assert out == "Job remote (abc12345) started" and m.list() == []
    command, kw = seen[0]
    assert shlex.split(command)[:3] == ["jobs", "create", "--cwd"] and kw["cwd"] == str(Path(tmp_path))
    assert "--model" in shlex.split(command) and "mine" in shlex.split(command)  # the user's own value comes later
    await m.close()


async def test_agent_rows_carry_the_job_of_a_job_session(tmp_path, monkeypatch):
    server, m, c = await gateway(tmp_path, monkeypatch, daemon=True)
    await jobs(server, "create --name nightly keep going")
    row = m.get("nightly")
    m.db.update_agent_job(row["id"], last_tick_at=c.now())
    m.pause("nightly")
    rows = {r["id"]: r for r in (await call(server, "session.active_list"))["sessions"]}
    mine = rows[row["session_id"]]
    assert (mine["job_name"], mine["job_state"], mine["last_tick_at"]) == ("nightly", "paused", c.now())
    ordinary = rows[server.session.session_id]
    assert "job_name" not in ordinary and "job_state" not in ordinary
    await m.close()


async def test_stored_session_rows_carry_the_job_until_it_is_removed(tmp_path, monkeypatch):
    server, m, c = await gateway(tmp_path, monkeypatch, daemon=True)
    await jobs(server, "create --name nightly keep going")
    row = m.get("nightly")
    m.db.update_agent_job(row["id"], last_tick_at=c.now())

    async def stored():
        return {r["id"]: r for r in (await call(server, "session.list", {}))["sessions"]}

    mine = (await stored())[row["session_id"]]
    assert (mine["job_name"], mine["job_state"], mine["last_tick_at"]) == ("nightly", "active", c.now())
    assert "job_name" not in (await stored())[server.session.session_id]
    assert "Removed job nightly" in await jobs(server, "rm nightly")
    assert "job_name" not in (await stored())[row["session_id"]]  # the session itself stays, as history
    await m.close()


async def test_jobs_is_completed_and_listed_under_autonomy_in_the_help(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    items = (await call(server, "complete.slash", {"text": "/job"}))["items"]
    assert [i["text"] for i in items if i["kind"] == "command"] == ["/jobs"]
    catalog = await call(server, "commands.catalog", {})
    autonomy = next(c for c in catalog["categories"] if c["name"] == "Autonomy")
    assert "/jobs" in [p[0] for p in autonomy["pairs"]] and catalog["canon"]["/jobs"] == "/jobs"
    shown = dict(autonomy["pairs"])["/jobs"]  # /help shows the first help line only
    assert "create|add|new" in shown and "<prompt>" in shown
    await m.close()


async def test_create_persists_yolo_ok_only_when_the_flag_is_given(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    await jobs(server, "create --name plain do it")
    await jobs(server, "create --name wild --mode yolo --yolo-ok do it")
    assert m.get("plain")["yolo_ok"] == 0 and m.get("plain")["permission_mode"] == "auto"
    assert m.get("wild")["yolo_ok"] == 1 and m.get("wild")["permission_mode"] == "yolo"
    assert "--yolo-ok" in await jobs(server, "create --name bad --mode yolo do it")
    assert [j["name"] for j in m.list()] == ["plain", "wild"]
    await m.close()


async def test_add_and_new_are_aliases_of_create(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    assert "Job one" in await jobs(server, "add --name one do it")
    assert "Job two" in await jobs(server, "new --name two --interval 5m do it")
    assert [j["name"] for j in m.list()] == ["one", "two"] and m.get("two")["interval"] == "5m"
    assert "/jobs create: a job needs a prompt" in await jobs(server, "add")
    await m.close()


async def test_yolo_flag_creates_a_yolo_job_with_a_warning_and_a_badge(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    out = await jobs(server, "add --yolo --name wild do it")
    row = m.get("wild")
    assert (row["permission_mode"], row["yolo_ok"]) == ("yolo", 1) and row["prompt"] == "do it"
    assert "permissions [YOLO]" in out
    assert "YOLO: this job runs without permission prompts; hardline rules, secret and protected-path guards" in out
    await jobs(server, "create --name calm do it")
    assert "YOLO" not in (await jobs(server, "status calm")).replace("yolo_ok", "")
    table = {line.split()[0]: line for line in (await jobs(server, "list")).splitlines()[1:]}
    assert "[YOLO]" in table["wild"] and "[YOLO]" not in table["calm"] and " auto " in table["calm"]
    detail = await jobs(server, "status wild")
    assert "permissions [YOLO]  yolo_ok yes" in detail
    assert "permissions auto  yolo_ok no" in await jobs(server, "status calm")
    await m.close()


async def test_a_flag_after_the_prompt_is_refused_and_creates_nothing(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    before = set(server.live)
    out = await jobs(server, "create do it --yolo")
    assert "flags must come before the prompt: found '--yolo' after it" in out
    assert m.list() == [] and set(server.live) == before
    await m.close()


def test_cli_jobs_create_forwards_to_the_daemon(tmp_path, monkeypatch):
    import os

    from click.testing import CliRunner

    from k3code.cli import cli

    seen = []

    async def daemon(command, **kw):
        seen.append((command, kw))
        return "Job wild (abc12345) started"

    monkeypatch.setattr("k3code.daemon.slash_via_daemon", daemon)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["jobs", "create", "--name", "wild", "--interval", "daily 09:00", "--yolo", "x y"])
    assert result.exit_code == 0, result.output
    assert "Job wild" in result.output
    command, kw = seen[0]
    here = os.path.realpath(tmp_path)
    assert shlex.split(command) == ["jobs", "create", "--cwd", here, "--name", "wild", "--interval", "daily 09:00"] + [
        "--yolo",
        "x y",
    ]
    assert kw["cwd"] == here


def test_cli_jobs_create_keeps_the_double_dash_and_fails_on_a_refusal(tmp_path, monkeypatch):
    """click dropped a leading ``--``, so ``-- explain --interval`` reached the daemon as a flag after the prompt (and
    was refused), and a refused create still exited 0."""
    from click.testing import CliRunner

    from k3code.cli import cli
    from k3code.commands.jobs import JobsUsageError, parse_create

    seen = []

    async def daemon(command, **kw):  # the daemon's own parser answers
        seen.append(shlex.split(command))
        try:
            return f"Job started: {parse_create(seen[-1][2:]).prompt!r}"
        except JobsUsageError as e:
            return f"/jobs create: {e}"

    monkeypatch.setattr("k3code.daemon.slash_via_daemon", daemon)
    monkeypatch.chdir(tmp_path)
    ok = CliRunner().invoke(cli, ["jobs", "create", "--", "explain", "--interval"])
    assert ok.exit_code == 0, ok.output
    assert seen[0][4:] == ["--", "explain", "--interval"] and "Job started: 'explain --interval'" in ok.output
    refused = CliRunner().invoke(cli, ["jobs", "create", "fix", "it", "--yolo"])
    assert refused.exit_code == 1 and "/jobs create: flags must come before the prompt" in refused.output


async def test_resume_of_an_imported_job_creates_its_session_first(tmp_path, monkeypatch):
    server, m, c = await gateway(tmp_path, monkeypatch, daemon=True)
    m.create(session_id="", name="old", prompt="keep going", interval="5m", imported_notes=["a note"])
    assert m.get("old")["state"] == "paused" and m.get("old")["session_id"] == ""
    assert "active" in await jobs(server, "resume old")
    row = m.get("old")
    assert row["state"] == "active" and row["session_id"] in server.live
    assert server.live[row["session_id"]].stored.meta["origin"] == "job"
    await m.close()


async def test_resume_of_a_guarded_job_refuses_and_makes_no_session(tmp_path, monkeypatch):
    server, m, c = await gateway(tmp_path, monkeypatch, daemon=True)
    guards = {"gate": "python3 bin/check.py", "allowed_paths": ["notes/**"], "fidelity": []}
    m.create(
        session_id="",
        name="guarded",
        prompt="keep going",
        interval="5m",
        imported_notes=["gate: EXACT, convert"],
        description="Tidies notes",
        guards=guards,
        session_policy="fresh",
    )
    before, live = m.get("guarded"), set(server.live)
    out = await jobs(server, "resume guarded")
    assert "guard enforcement is not available in this build yet" in out
    assert m.get("guarded") == before and set(server.live) == live  # no session made, nothing changed
    assert "is not available" in await jobs(server, "bg guarded")  # the daemon's start path refuses too
    status = await jobs(server, "status guarded")
    assert "Tidies notes" in status and "gate: python3 bin/check.py" in status and "session fresh" in status
    assert "allowed paths: notes/**" in status and "guards stored, not enforced" in status
    await m.close()
