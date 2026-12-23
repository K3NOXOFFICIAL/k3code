"""A job's ``precheck`` decides whether a cycle's turn runs; it runs only inside the job's containment."""

from __future__ import annotations

import asyncio

import pytest

from k3code.automation import job_limits
from k3code.automation.jobs import STANDBY_RETRY_S
from k3code.automation.precheck import TIMEOUT_S
from k3code.automation.server_runner import ServerRunner
from k3code.permissions.containment import JobContainment
from k3code.reliability import sandbox
from test_k3task_pause import job_server, new_task, runs, until

bwrap = pytest.mark.skipif(not sandbox.usable(), reason="bwrap unavailable here")


async def checked(tmp_path, monkeypatch, command, *, clone=True, before=None, **guards):
    """A task whose first cycle has this precheck: ``(server, manager, live, job, prompts of its turns, clone)``."""
    tmp_path.mkdir(exist_ok=True)
    server, m = job_server(tmp_path, monkeypatch)
    server.config.jobs.work_root = str(tmp_path / "jobs")
    prompts = []

    async def turn(session, prompt, **kw):
        prompts.append(prompt)
        return "done", "worked"

    monkeypatch.setattr(server, "_run_one_turn", turn)
    create, work = m.create, tmp_path / "jobs" / "checked" / "work"

    def guarded(*args, **kw):
        row = create(*args, **{**kw, "name": "checked"})
        m.db.update_agent_job(row["id"], guards={"precheck": command.format(tmp=tmp_path), **guards})
        return m.get(row["id"])

    monkeypatch.setattr(m, "create", guarded)
    if clone:
        (work / ".git").mkdir(parents=True)
    live, job = await new_task(server, m, tmp_path, "--once")
    if before is not None:
        before(server, m, live, job)
    await until(lambda: runs(m, job) and runs(m, job)[0] != "running")
    return server, m, live, job, prompts, work


@bwrap
async def test_exit_0_runs_the_turn(tmp_path, monkeypatch):
    _, m, _, job, prompts, work = await checked(tmp_path, monkeypatch, "pwd > here")
    assert runs(m, job)[0] == "completed" and len(prompts) == 1
    assert (work / "here").read_text().strip() == str(work)
    await m.close()


@bwrap
async def test_exit_10_is_a_standby_that_costs_no_turn_and_no_daily_cycle(tmp_path, monkeypatch):
    _, m, _, job, prompts, _ = await checked(tmp_path, monkeypatch, "exit 10", max_cycles_per_day=1)
    assert m.get(job)["next_run_at"] - m.clock.now() == STANDBY_RETRY_S  # a continuous job never spins on it
    await m.clock.advance(STANDBY_RETRY_S + 1)
    await until(lambda: len(runs(m, job)) >= 2)  # the cap of one cycle did not stop the second look
    row = m.get(job)
    assert set(runs(m, job)) <= {"standby", "running"} and prompts == []
    assert row["state"] == "active" and row["ticks"] == 0 and row["error_streak"] == 0
    assert "standby: the precheck found nothing to do" in m.log_path(job).read_text()
    await m.close()


@bwrap
@pytest.mark.parametrize(
    ("command", "error"),
    [("echo broken >&2; exit 3", "precheck exited with 3: broken"), ("sleep 60", "precheck timed out after 0.3 s")],
)
async def test_any_other_end_is_a_failed_run(tmp_path, monkeypatch, command, error):
    monkeypatch.setattr("k3code.automation.precheck.TIMEOUT_S", 0.3 if "sleep" in command else TIMEOUT_S)
    _, m, _, job, prompts, _ = await checked(tmp_path, monkeypatch, command)
    assert m.ticks(job)[-1]["error"] == error and runs(m, job)[0] == "failed" and prompts == []
    await until(lambda: m.get(job)["error_streak"] >= 1)
    assert m.get(job)["last_result"] == error and f"error: {error}" in m.log_path(job).read_text()
    await m.close()


def _hold(server, m, live, job):
    live.stored.meta["held"] = True


def _refuse_plan(server, m, live, job):
    type(server.goal_manager(live)).plan_refused = property(lambda self: True)


def _halt(server, m, live, job):
    type(server).halted = property(lambda self: True)


@bwrap
@pytest.mark.parametrize("before", [_hold, _refuse_plan, _halt])
async def test_a_held_run_starts_no_precheck(tmp_path, monkeypatch, before):
    from k3code.gateway.server import GatewayServer
    from k3code.goals import GoalManager

    monkeypatch.setattr(GatewayServer, "halted", GatewayServer.halted)  # both restored after the test
    monkeypatch.setattr(GoalManager, "plan_refused", GoalManager.plan_refused)
    _, m, _, job, prompts, work = await checked(tmp_path, monkeypatch, "touch ran", before=before)
    assert runs(m, job)[0] == "held" and prompts == [] and not (work / "ran").exists()
    await m.close()


@bwrap
async def test_a_kill_file_or_a_stop_during_the_precheck_starts_no_turn(tmp_path, monkeypatch):
    from k3code import tools

    real, seen = tools.tool_bash, {}

    async def bash(*args, **kw):
        out = await real(*args, **kw)
        seen["during"]()
        return out

    monkeypatch.setattr(tools, "tool_bash", bash)

    def kill(server, m, live, job):
        seen["during"] = m.kill_path(job).touch

    _, m, _, job, prompts, _ = await checked(tmp_path / "a", monkeypatch, "true", before=kill)
    await until(lambda: m.get(job)["state"] == "stopped")
    assert m.get(job)["stop_reason"] == "kill" and prompts == [] and not m.kill_path(job).exists()
    await m.close()

    def stop(server, m, live, job):
        seen["during"] = lambda: live.stored.meta.update(held=True)

    _, m, _, job, prompts, _ = await checked(tmp_path / "b", monkeypatch, "true", before=stop)
    assert runs(m, job)[0] == "held" and prompts == []
    await m.close()


@bwrap
async def test_the_command_sees_no_daemon_secret_and_writes_only_in_the_clone(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_TEST_API_KEY", "daemon-secret")
    command = 'echo "[$K3CODE_TEST_API_KEY]" > seen; touch ../outside {tmp}/outside; exit 0'
    _, m, _, job, prompts, work = await checked(tmp_path, monkeypatch, command)
    assert runs(m, job)[0] == "completed" and (work / "seen").read_text() == "[]\n"
    assert not (tmp_path / "outside").exists() and not (work.parent / "outside").exists()
    await m.close()


@pytest.mark.parametrize("why", ["off", "unusable", "no clone", "link", "hardline"])
async def test_what_cannot_be_contained_is_refused(tmp_path, monkeypatch, why):
    command, clone, error = "touch {tmp}/ran", why not in ("no clone", "link"), "sandbox"
    if why == "off":
        monkeypatch.setattr(sandbox, "disabled", lambda: True)
    elif why == "unusable":
        monkeypatch.setattr(sandbox, "disabled", lambda: False)
        monkeypatch.setattr(sandbox, "usable", lambda: False)
        error = "bubblewrap is unusable"
    elif why == "no clone":
        error = f"clone {tmp_path / 'jobs' / 'checked' / 'work'} does not exist"
    elif why == "link":
        (tmp_path / "jobs" / "checked").mkdir(parents=True)
        (tmp_path / "other").mkdir()
        (tmp_path / "jobs" / "checked" / "work").symlink_to(tmp_path / "other")
        error = "is a link to another place"
    else:
        command, error = "sudo true", "hardline"
    _, m, _, job, prompts, _ = await checked(tmp_path, monkeypatch, command, clone=clone)
    run = m.ticks(job)[-1]
    assert run["status"] == "failed" and run["error"].startswith("precheck refused: ") and error in run["error"]
    assert prompts == [] and not (tmp_path / "ran").exists()
    await m.close()


@pytest.mark.parametrize("link", [False, True])
async def test_a_git_that_is_no_real_directory_refuses_every_cycle(tmp_path, monkeypatch, link):
    """The sandbox follows a ``.git`` file: one that a precheck wrote would bind its target in the next cycle."""
    work = tmp_path / "jobs" / "checked" / "work"
    work.mkdir(parents=True)
    command = 'echo "gitdir: {tmp}/other" > .git; exit 10'
    _, m, _, job, prompts, _ = await checked(tmp_path, monkeypatch, command, clone=False)
    assert "not a real directory" in m.ticks(job)[-1]["error"] and not (work / ".git").exists()
    (tmp_path / "other").mkdir()
    if link:
        (work / ".git").symlink_to(tmp_path / "other")
    else:
        (work / ".git").write_text(f"gitdir: {tmp_path / 'other'}\n")
    await until(lambda: m.get(job)["error_streak"] >= 1)
    await m.clock.advance(6)
    await until(lambda: len(runs(m, job)) >= 2 and "running" not in runs(m, job))
    assert set(runs(m, job)) == {"failed"} and prompts == []
    assert all("not a real directory" in t["error"] for t in m.ticks(job))
    await m.close()


async def test_a_session_contained_for_another_job_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "jobs"
    (root / "other" / "work" / ".git").mkdir(parents=True)

    def contain(server, m, live, job):
        live.perms.containment = JobContainment(job="other", work_root=str(root))

    _, m, _, job, prompts, _ = await checked(tmp_path, monkeypatch, "touch ran", before=contain)
    assert "contained for the job 'other', not 'checked'" in m.ticks(job)[-1]["error"] and prompts == []
    assert not (root / "other" / "work" / "ran").exists()
    await m.close()


@bwrap
@pytest.mark.parametrize("held_by", ["kill", "halt"])
async def test_a_kill_or_a_halt_while_the_tick_waits_for_a_turn_runs_no_precheck(tmp_path, monkeypatch, held_by):
    from k3code.automation import server_runner
    from k3code.gateway.server import GatewayServer

    monkeypatch.setattr(GatewayServer, "halted", GatewayServer.halted)  # restored after the test
    monkeypatch.setattr(server_runner, "BUSY_POLL_S", 0.01)
    user_turn = asyncio.get_running_loop().create_task(asyncio.sleep(60))
    waits, real = asyncio.Event(), ServerRunner._not_now

    async def not_now(self, live, *args):
        if live.turn_in_flight:
            waits.set()
        return await real(self, live, *args)

    monkeypatch.setattr(ServerRunner, "_not_now", not_now)
    ends = []

    def user_types(server, m, live, job):
        live.turn_task = user_turn

        async def end():
            await waits.wait()
            m.kill_path(job).touch() if held_by == "kill" else _halt(server, m, live, job)
            user_turn.cancel()

        ends.append(asyncio.get_running_loop().create_task(end()))

    _, m, _, job, prompts, work = await checked(tmp_path, monkeypatch, "touch ran", before=user_types)
    assert waits.is_set() and prompts == [] and not (work / "ran").exists()
    assert runs(m, job)[0] == "held"
    await m.close()


@bwrap
async def test_a_stop_ends_the_running_precheck_and_starts_no_turn(tmp_path, monkeypatch):
    stops = []

    def stop(server, m, live, job):
        async def when_it_runs():
            await until((tmp_path / "jobs" / "checked" / "work" / "started").exists)
            stops.append(await server.interrupt_turn(live.session_id))

        stops.append(asyncio.get_running_loop().create_task(when_it_runs()))

    command = "touch started; sleep 3; touch ended"
    _, m, live, job, prompts, work = await checked(tmp_path, monkeypatch, command, before=stop)
    assert stops[1] is True and m.ticks(job)[0]["status"] == "interrupted" and prompts == []
    assert not (work / "ended").exists()
    await m.close()
    assert live.precheck_task is None


async def _during(tmp_path, monkeypatch, action):
    """A cycle whose precheck runs for a while, with ``action(server, live)`` awaited in the middle of it."""
    ends = []

    def begin(server, m, live, job):
        async def when_it_runs():
            await until((tmp_path / "jobs" / "checked" / "work" / "started").exists)
            await action(server, live)

        ends.append(asyncio.get_running_loop().create_task(when_it_runs()))

    out = await checked(tmp_path, monkeypatch, "touch started; sleep 3; touch ended", before=begin)
    await ends[0]
    return out


@bwrap
async def test_deleting_the_session_ends_its_running_precheck(tmp_path, monkeypatch):
    from k3code.gateway.server import _session_delete

    async def delete(server, live):
        assert (await _session_delete(server, {"session_id": live.session_id}))["deleted"]

    server, m, live, job, prompts, work = await _during(tmp_path, monkeypatch, delete)
    assert runs(m, job)[0] == "failed" and "no longer exists" in m.ticks(job)[0]["error"]
    assert prompts == [] and not (work / "ended").exists() and live.precheck_task is None
    assert server.store.get(live.session_id) is None and live.session_id not in server.live
    await m.close()


@bwrap
async def test_a_daemon_halt_ends_a_running_precheck_and_holds_the_job(tmp_path, monkeypatch):
    async def halt(server, live):
        await server.halt_daemon("test")

    _, m, live, job, prompts, work = await _during(tmp_path, monkeypatch, halt)
    assert runs(m, job)[0] == "held" and m.get(job)["state"] == "active"  # it goes on after /daemon resume
    assert prompts == [] and not (work / "ended").exists() and not live.user_stopped
    await m.close()


@bwrap
@pytest.mark.parametrize(("deleted", "status"), [(True, "failed"), (False, "held")])
async def test_a_session_that_went_away_during_the_precheck_gets_no_turn(tmp_path, monkeypatch, deleted, status):
    from k3code import tools

    real, seen = tools.tool_bash, {}

    async def bash(*args, **kw):
        out = await real(*args, **kw)
        seen["during"]()
        return out

    monkeypatch.setattr(tools, "tool_bash", bash)

    def before(server, m, live, job):
        def gone():
            server.live.pop(live.session_id)
            if deleted:
                server.store.delete(live.session_id)

        seen["during"] = gone

    _, m, _, job, prompts, _ = await checked(tmp_path, monkeypatch, "true", before=before)
    assert runs(m, job)[0] == status and prompts == []
    await m.close()


def test_the_guards_a_precheck_brings():
    assert job_limits.refused_guards({"precheck": "true", "host_exec": False}) == []
    assert job_limits.refused_guards({"precheck": None}) == []
    [why] = job_limits.refused_guards({"precheck": "true", "host_exec": True})
    assert why.startswith("host_exec (") and "never on the host" in why
    assert "  precheck: test -s todo" in job_limits.limit_lines({"precheck": "test -s todo"})
