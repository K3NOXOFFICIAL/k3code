"""`k3code task`: the continuous task job, the /task command and the shell command that sends it to the daemon."""

from __future__ import annotations

import shlex
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from auto_helpers import clock, make_db
from k3code.automation.jobs import BACKOFF_S, MAX_ERROR_STREAK, JobManager
from k3code.automation.runner import LOOP_COMPLETE, RunResult
from k3code.automation.store import AutomationDB
from k3code.cli import cli
from k3code.commands import task as task_mod
from k3code.commands.jobs import JobsUsageError
from m1cmd_helpers import rpc
from test_auto_jobs import CountingRunner, failed, mk, settle
from test_autonomy_gateway import make, start
from test_cmd_jobs import NO_GATE, BlockedRunner


class PacedRunner(CountingRunner):
    """A fake runner whose ticks take 10 s, so an endless task cannot spin on the fake clock."""

    async def run_prompt(self, prompt, **kw):
        await self.clock.sleep(10)
        return await super().run_prompt(prompt, **kw)


def paced(tmp_path, monkeypatch, results=None):
    c, db, r, m = mk(tmp_path, monkeypatch, PacedRunner(results))
    r.clock = c
    return c, db, r, m


def add(m, **kw):
    return m.create(session_id="s", prompt="FULL fix {it}", task="fix {it}", **{"forever": True, **kw})


def done(text="ok"):
    return RunResult(status="completed", text=text)


def test_the_packaged_prompt_holds_the_hard_stops_the_notes_and_the_backup_rule():
    text = " ".join(task_mod.task_prompt("fix it").split())
    for stop in ("Delete data", "Spend money", "keys or credentials", "Merge, publish", "Restart", "Send messages"):
        assert stop in text
    assert "belongs to other people" in text and "copy each file before you edit it" in text
    assert "`DONE.md`" in text and "append it once to `ASK.md`" in text and "keep working" in text
    assert "same error 3 times: try one other approach" in text and "BLOCKED in `ASK.md`" in text
    assert "start no other agents" in text


# ── the job ──


async def test_a_finished_tick_schedules_the_next_with_keep_going_and_a_loop_complete_does_not_end_it(
    tmp_path, monkeypatch
):
    c, db, r, m = paced(tmp_path, monkeypatch, [done(f"a\n{LOOP_COMPLETE}"), done(f"b\n{LOOP_COMPLETE}")])
    row = add(m)
    await settle()
    await c.advance(11)
    await c.advance(11)
    first, second = (p["prompt"] for p in r.prompts[:2])
    assert first == "FULL fix {it}"  # no footer
    assert "There is no end" in second and "fix {it}" in second and "FULL" not in second
    assert "destructive" in second and LOOP_COMPLETE not in second
    assert (
        "hard stops of your first message stay in force" in second and "`ASK.md`" in second and "Never wait" in second
    )
    assert db.get_agent_job(row["id"])["state"] == "active"
    await m.close()


async def test_a_task_resumes_after_a_restart_and_stop_ends_it(tmp_path, monkeypatch):
    c, db, r, m = paced(tmp_path, monkeypatch)
    row = add(m)
    await settle()
    await c.advance(11)
    await m.close()  # the daemon goes down
    before = len(r.prompts)
    m2 = JobManager(db, r, c)
    assert m2.resume_all() == 1
    await settle()
    await c.advance(11)
    assert len(r.prompts) > before and "There is no end" in r.prompts[-1]["prompt"]
    m2.stop(row["id"])
    await settle()
    n = len(r.prompts)
    await c.advance(1000)
    assert len(r.prompts) == n and db.get_agent_job(row["id"])["state"] == "stopped"
    await m2.close()


async def test_the_full_prompt_is_sent_until_a_tick_completed_and_failures_never_end_the_task(tmp_path, monkeypatch):
    bad = [failed(), RunResult(status="blocked"), RunResult(status="needs_input")]
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner([*bad, *[failed()] * MAX_ERROR_STREAK]))
    row = add(m)
    await settle()
    for want in range(1, MAX_ERROR_STREAK + 3):
        job = db.get_agent_job(row["id"])
        delay = BACKOFF_S[min(want, len(BACKOFF_S)) - 1]
        assert (job["state"], job["error_streak"]) == ("active", want)
        assert job["next_run_at"] == pytest.approx(c.now() + delay, abs=2)
        await c.advance(job["next_run_at"] - c.now())
    assert {p["prompt"] for p in r.prompts} == {"FULL fix {it}"}
    await m.close()


@pytest.mark.parametrize("status", ["failed", "blocked", "needs_input", "interrupted"])
async def test_a_task_over_budget_pauses_whatever_the_tick_returned_and_a_resume_does_not_tick(
    tmp_path, monkeypatch, status
):
    c, db, r, m = paced(tmp_path, monkeypatch, [RunResult(status=status, extra={"cost_usd": 0.6})])
    row = add(m, budget_usd=1.0)
    await settle()
    await c.advance(11)
    assert db.get_agent_job(row["id"])["state"] == "active"
    await c.advance(BACKOFF_S[-1])  # past any retry delay: the second tick reaches the cap
    await c.advance(11)
    job = db.get_agent_job(row["id"])
    assert job["state"] == "paused" and job["stop_reason"].startswith("budget: $1.2000")
    n = len(r.prompts)
    m.resume(row["id"])
    await settle()
    await c.advance(BACKOFF_S[-1])
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == n and job["state"] == "paused" and job["stop_reason"].startswith("budget")
    await m.close()


async def test_identical_ticks_delay_a_task_instead_of_pausing_it(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner([done("same")]))
    row = add(m)
    await settle()
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == 3 and job["state"] == "active"
    assert job["next_run_at"] == pytest.approx(c.now() + BACKOFF_S[0], abs=1)
    await c.advance(BACKOFF_S[0] + 1)
    assert len(r.prompts) == 4
    assert db.get_agent_job(row["id"])["next_run_at"] == pytest.approx(c.now() + BACKOFF_S[1], abs=2)
    await m.close()


async def test_once_runs_one_turn(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    row = add(m, forever=False, max_turns=1)
    await settle()
    assert [p["prompt"] for p in r.prompts] == ["FULL fix {it}"]
    assert db.get_agent_job(row["id"])["state"] == "done"
    await m.close()


async def test_a_pause_lets_the_running_tick_end_and_a_resume_starts_no_second_one(tmp_path, monkeypatch):
    c, db, r, m = paced(tmp_path, monkeypatch, [done("same")])
    row = add(m)
    await settle()
    m.pause(row["id"], finish_tick=True)
    m.resume(row["id"])
    await settle()
    m.pause(row["id"], finish_tick=True)
    await c.advance(11)
    job = db.get_agent_job(row["id"])
    assert (len(r.prompts), job["ticks"], job["state"]) == (1, 1, "paused")
    m.resume(row["id"])
    for _ in range(3):
        await c.advance(11)
    assert db.get_agent_job(row["id"])["next_run_at"] > c.now()  # identical ticks: it sleeps now
    task = m._tasks[row["id"]]
    m.pause(row["id"], finish_tick=True)
    await settle()
    assert task.cancelled()
    await m.close()


# ── /task ──


async def gateway(tmp_path, monkeypatch, *, daemon=True):
    server = make(tmp_path, monkeypatch, [], **NO_GATE)
    await start(server, tmp_path)
    manager = JobManager(make_db(tmp_path), BlockedRunner(), clock())
    server.automation = SimpleNamespace(agent_jobs=manager, counts=dict)
    server.socket_path = tmp_path / "gateway.sock" if daemon else None
    session = next(iter(server.live.values()))

    async def run(arg):
        return await task_mod.TaskCommand().handle(server, session.session_id, arg)

    return server, manager, run


async def test_create_list_and_stop(tmp_path, monkeypatch):
    server, m, run = await gateway(tmp_path, monkeypatch)
    out = await run("create --effort high -- keep the tests green")
    row = m.get(out["job"])
    assert (row["task"], row["forever"], row["permission_mode"], row["caps"]) == ("keep the tests green", 1, "auto", {})
    assert "keep the tests green" in row["prompt"] and "__TASK__" not in row["prompt"]
    assert server.live[out["session_id"]].stored.meta["reasoning_effort"] == "high"
    once = m.get((await run("create --once tidy up"))["job"])
    assert (once["forever"], once["caps"]) == (0, {"max_turns": 1})
    job = m.create(session_id="other", prompt="p", name="plain", forever=True)
    listed = (await run("list"))["message"]
    assert "keep the tests green" in listed and "plain" not in listed
    modes = {line.split()[0]: line.split()[2] for line in listed.splitlines() if " active " in line}
    assert (modes[row["name"]], modes[once["name"]]) == ("continuous", "once")
    assert "is empty" in (await run("stop ''"))["message"]
    assert "not a task" in (await run("stop plain"))["message"]
    assert m.get(row["id"])["state"] == m.get(once["id"])["state"] == "active"
    await run(f"stop {row['id']}")
    assert (m.get(row["id"])["state"], m.get(once["id"])["state"]) == ("stopped", "active")
    await run("stop")
    assert (m.get(once["id"])["state"], m.get(job["id"])["state"]) == ("stopped", "active")
    await m.close()


async def test_stop_a_task_ends_its_sessions_running_turn(tmp_path, monkeypatch):
    """A task's session is the task itself: /task stop must end its running turn now, as the agent view's stop does.
    jobs.stop alone cancels the tick and leaves the turn running."""
    server, m, run = await gateway(tmp_path, monkeypatch)
    out = await run("create keep the tests green")
    row = m.get(out["job"])
    live = server.live[out["session_id"]]
    live.streaming = True  # the task's turn is running
    await run(f"stop {row['id']}")
    assert m.get(row["id"])["state"] == "stopped"
    assert live.stored.meta.get("held") is True  # the session is held: its turn is stopped
    await m.close()


async def test_stop_a_done_task_leaves_its_session_alone(tmp_path, monkeypatch):
    """A done task has nothing to stop: holding its session would mark a finished task as stopped by the user."""
    server, m, run = await gateway(tmp_path, monkeypatch)
    out = await run("create keep the tests green")
    m.db.update_agent_job(out["job"], state="done")
    await run(f"stop {out['job']}")
    assert m.get(out["job"])["state"] == "done"
    assert "held" not in server.live[out["session_id"]].stored.meta
    await m.close()


async def test_stop_all_leaves_a_task_that_ends_meanwhile_alone(tmp_path, monkeypatch):
    """Stopping one task takes a while; a task that is done by the time its turn comes is not held."""
    server, m, run = await gateway(tmp_path, monkeypatch)
    made = {out["session_id"]: out["job"] for out in [await run("create one"), await run("create two")]}
    hold, held = server.hold_session, []

    async def hold_while_the_other_ends(session):
        held.append(session.session_id)
        for session_id, job in made.items():
            if session_id not in held:
                m.db.update_agent_job(job, state="done")
        return await hold(session)

    monkeypatch.setattr(server, "hold_session", hold_while_the_other_ends)
    await run("stop")
    assert len(held) == 1
    assert sorted(m.get(job)["state"] for job in made.values()) == ["done", "stopped"]
    await m.close()


async def test_a_task_session_starts_no_agents_and_a_jobs_session_may(tmp_path, monkeypatch):
    server, m, run = await gateway(tmp_path, monkeypatch)
    task = server.live[(await run("create do it"))["session_id"]]
    assert task.no_subagents and server.store.get(task.session_id).meta["no_subagents"] is True
    sid = next(iter(server.live))
    await rpc(server, "slash.exec", {"session_id": sid, "command": "jobs create --name plain keep it tidy"})
    assert not server.live[m.get("plain")["session_id"]].no_subagents
    await m.close()


async def test_jobs_pause_and_resume_keep_the_task_session_in_step(tmp_path, monkeypatch):
    server, m, run = await gateway(tmp_path, monkeypatch)
    out = await run("create do it")
    live, sid = server.live[out["session_id"]], next(iter(server.live))
    await settle()

    async def jobs(line):
        res = await rpc(server, "slash.exec", {"session_id": sid, "command": f"jobs {line} {out['job']}"})
        return res["result"]["output"]

    assert "now paused" in await jobs("pause")
    assert live.stored.meta["task_paused"] is True and m.get(out["job"])["state"] == "paused"
    assert "now active" in await jobs("resume")
    assert "task_paused" not in live.stored.meta and not live.task_paused
    await settle()
    assert len(m.runner.prompts) == 1  # the tick was never cancelled, so no second one began
    await m.close()


@pytest.mark.parametrize(
    ("arg", "message"),
    [
        ("create --model no-such-model do it", "no-such-model"),
        ("create --provider nope do it", "Unknown provider"),
        ("create --effort wild do it", "Unknown effort"),
        ("create --mode yolo do it", "only with --yolo"),
        ("create --interval 5m do it", "unknown flag"),
        ("create", "needs a text"),
    ],
)
async def test_a_refused_task_leaves_no_job_and_no_session(tmp_path, monkeypatch, arg, message):
    server, m, run = await gateway(tmp_path, monkeypatch)
    before = set(server.live)
    out = (await run(arg))["message"]
    assert out.startswith("/task create: ") and message in out
    assert m.list() == [] and set(server.live) == before


async def test_outside_the_daemon_a_task_is_forwarded_or_refused(tmp_path, monkeypatch):
    _, m, run = await gateway(tmp_path, monkeypatch, daemon=False)
    sent = []

    async def forward(command, origin):
        sent.append(shlex.split(command))
        return "Task x started"

    monkeypatch.setattr(task_mod, "_forward", forward)
    monkeypatch.setattr(task_mod, "_daemon_up", lambda: False)
    assert "no k3code daemon" in (await run("create do it"))["message"]
    monkeypatch.setattr(task_mod, "_daemon_up", lambda: True)
    assert (await run("create do it"))["message"] == "Task x started"
    assert sent[0][:3] == ["task", "create", "--cwd"] and sent[0][-2:] == ["do", "it"] and m.list() == []


def test_the_own_prompt_file_wins_and_needs_the_placeholder(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    assert "RESULT: DONE" in task_mod.task_prompt("x")  # the packaged one
    (tmp_path / "task_prompt.md").write_text("Do __TASK__ now")
    assert task_mod.task_prompt("x") == "Do x now"
    (tmp_path / "task_prompt.md").write_text("Do it")
    with pytest.raises(JobsUsageError, match="no __TASK__ placeholder"):
        task_mod.task_prompt("x")


# ── the shell command ──


def invoke(monkeypatch, *args, out="Task x started"):
    sent = []

    async def slash(command, **kw):
        sent.append(shlex.split(command))
        return out

    monkeypatch.setattr("k3code.daemon.slash_via_daemon", slash)
    return CliRunner().invoke(cli, ["task", *args]), sent


def test_cli_forms(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    cwd = f"--cwd={tmp_path.resolve()}"
    assert invoke(monkeypatch, "fix it's bug")[1] == [["task", "create", cwd, "--", "fix it's bug"]]
    assert invoke(monkeypatch, "--once", "--model", "m", "a b")[1] == [
        ["task", "create", cwd, "--model=m", "--once", "--", "a b"]
    ]
    assert invoke(monkeypatch, "--", "--yolo is text")[1] == [["task", "create", cwd, "--", "--yolo is text"]]
    assert invoke(monkeypatch, "list")[1] == [["task", "list"]]
    assert invoke(monkeypatch, "stop")[1] == [["task", "stop"]]
    assert invoke(monkeypatch, "stop", "")[1] == [["task", "stop", ""]]


def test_cli_fails_when_the_task_was_refused_or_no_text_was_given(monkeypatch):
    assert invoke(monkeypatch, "x", out="/task create: no")[0].exit_code == 1
    result, sent = invoke(monkeypatch)  # stdin is not a terminal
    assert result.exit_code == 2 and "give the task" in result.output and sent == []


@pytest.mark.parametrize(("length", "flags"), [("yes", []), ("until done", ["--until-done"]), ("no", ["--once"])])
def test_guided_prompt_asks_only_what_the_flags_leave_open(monkeypatch, tmp_path, length, flags):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    asked = []

    class Fake:
        def select(self, key, message, choices, default=None):
            asked.append(key)
            assert "yolo" not in choices
            return {"effort": "high", "continuous": length}.get(key, default)

        def text(self, key, message, default="", secret=False):
            asked.append(key)
            return "do it"

    values, switches, text = task_mod.guided(Fake(), {"--model": ["m"]}, set())
    assert asked == ["provider", "effort", "mode", "continuous", "task"]
    assert (switches, text) == (set(flags), "do it")
    assert values == {"--model": ["m"], "--effort": ["high"], "--mode": ["auto"]}
    command = shlex.split(task_mod.cli_command([], "/w", interactive=True, prompter=Fake()))
    assert command == ["task", "create", "--cwd=/w", "--effort=high", "--mode=auto", *flags, "--", "do it"]
    asked.clear()
    assert task_mod.guided(Fake(), {}, {"--until-done"})[1] == {"--until-done"} and "continuous" not in asked


@pytest.mark.parametrize(
    ("args", "flags", "text"),
    [
        (["create", "fix it"], [], "fix it"),
        (["create", "--once", "x"], ["--once"], "x"),
        (["--", "create", "a", "file"], [], "create a file"),
        (["create", "--", "create", "a", "file"], [], "create a file"),
    ],
)
def test_the_shell_command_takes_create_as_the_subcommand(args, flags, text):
    command = shlex.split(task_mod.cli_command(args, "/w", interactive=False))
    assert command == ["task", "create", "--cwd=/w", *flags, "--", text]


def test_a_database_without_the_task_column_is_migrated(tmp_path):
    db = make_db(tmp_path)
    db._db.execute("ALTER TABLE agent_jobs DROP COLUMN task")
    db._db.commit()
    again = AutomationDB(db.path)
    row = again.create_agent_job(id="a", name="a", session_id="s", prompt="p", created_at=1.0)
    assert row["task"] == ""


async def test_a_k3task_session_cannot_create_a_task(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch)
    session = next(iter(server.live.values()))
    session.stored.meta["no_subagents"] = True
    before = set(server.live)
    res = await rpc(server, "slash.exec", {"session_id": session.session_id, "command": "task create do it"})
    assert "may not start sub-agents or background sessions" in str(res)
    assert m.list() == [] and set(server.live) == before
    await m.close()
