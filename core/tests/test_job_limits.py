"""The guards the job loop enforces (cap, idle backoff, cycle timeout); a row with any other guard never runs."""

from __future__ import annotations

import pytest

from k3code.automation import job_limits
from k3code.automation.jobs import JobManager
from k3code.automation.runner import RunResult
from k3code.commands.jobs import _detail
from test_auto_jobs import CountingRunner, failed, mk, settle

IDLE = {"tool_calls": ["read"]}


def add(m, guards, interval="5m"):
    return m.create(
        session_id="s", name="limited", prompt="p", interval=interval, forever=True, imported_notes=[], guards=guards
    )["id"]


def done(*tools):
    return RunResult("completed", "ok", extra={"tool_calls": list(tools)})


@pytest.mark.parametrize(
    "guards",
    [
        {"max_cycles_per_day": 5, "gate": "true"},
        {"idle_backoff": True, "precheck": "true"},
        {"cycle_timeout_s": 60, "gate": "true"},
        {"cycle_timeout_s": 29},
        {"cycle_timeout_s": 86401},
        {"cycle_timeout_s": 60.0},
        {"cycle_timeout_s": "60"},
        {"cycle_timeout_s": True},
        {"host_exec": False},
        {"made_up": None},
        {"max_cycles_per_day": 0},
        {"max_cycles_per_day": True},
    ],
)
async def test_a_guard_that_is_not_enforced_refuses_the_job(tmp_path, monkeypatch, guards):
    _, db, r, m = mk(tmp_path, monkeypatch)
    job = add(m, guards)
    with pytest.raises(ValueError, match="guard enforcement is not available"):
        m.start(job)
    db.update_agent_job(job, state="active")  # made active by another path
    m.resume_all()
    await settle()
    assert r.prompts == [] and db.get_agent_job(job)["state"] == "paused"
    await m.close()


@pytest.mark.parametrize("guards", [{"cycle_timeout_s": 30}, {"cycle_timeout_s": 86400}, {"cycle_timeout_s": None}, {}])
async def test_the_cycle_timeout_reaches_the_runner(tmp_path, monkeypatch, guards):
    c, _, r, m = mk(tmp_path, monkeypatch)
    job, seconds = add(m, guards), guards.get("cycle_timeout_s")
    m.start(job)
    await settle()
    assert [p["cycle_timeout_s"] for p in r.prompts] == [seconds]
    assert (f"cycle timeout {seconds} s" in _detail(m.get(job), c.now(), "log")) is (seconds is not None)
    await m.close()


async def test_the_daily_cap_waits_for_local_midnight_and_survives_a_restart(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    job = add(m, {"max_cycles_per_day": 2})
    m.start(job)
    await settle()
    await c.advance(301)
    await c.advance(301)
    midnight = job_limits.day_bounds(c.now())[1]
    row = db.get_agent_job(job)
    assert len(r.prompts) == 2 and row["state"] == "active" and row["next_run_at"] == midnight
    assert "daily cap: 2 cycles" in m.log_path(job).read_text()
    await m.close()
    again = JobManager(db, r, c)
    again.resume_all()
    again.tick_now(job)  # "run now" does not lift the cap either
    await settle()
    assert len(r.prompts) == 2
    await c.advance(midnight - c.now() + 1)
    assert len(r.prompts) == 3
    await again.close()


async def test_a_held_tick_does_not_use_up_the_daily_cap(tmp_path, monkeypatch):
    held = failed("paused", extra={"held": True})
    c, _, r, m = mk(tmp_path, monkeypatch, CountingRunner([held, held, done("bash")]))
    m.start(add(m, {"max_cycles_per_day": 1}))
    await settle()
    await c.advance(31)
    await c.advance(31)
    assert len(r.prompts) == 3
    await m.close()


async def test_idle_cycles_stretch_the_interval_until_one_does_work(tmp_path, monkeypatch):
    replies = [done(), done("read"), failed(), done("grep"), done("glob"), done("bash"), done()]
    for i, reply in enumerate(replies):
        reply.text = f"reply {i}"  # no two alike: the loop guard stays quiet
    c, db, _, m = mk(tmp_path, monkeypatch, CountingRunner(replies))
    job = add(m, {"idle_backoff": {"max_factor": 4, "dwell": 2}})
    m.start(job)
    await settle()
    waits = []
    for _ in replies:
        waits.append(round(db.get_agent_job(job)["next_run_at"] - c.now()))
        await c.advance(waits[-1])
    # idle, idle (2x), a failure (its own backoff), idle (3 in a row), idle (4x), work, idle
    assert waits == [300, 600, 5, 600, 1200, 300, 300]
    await m.close()


async def test_a_resume_ends_the_idle_wait_and_no_setting_means_no_wait(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner(extra=IDLE))
    job = add(m, {"idle_backoff": {"dwell": 1}})
    m.start(job)
    await settle()
    assert db.get_agent_job(job)["next_run_at"] - c.now() == 600
    m.pause(job)
    m.resume(job)
    await settle()
    assert len(r.prompts) == 2
    m.stop(job)
    plain = m.create(session_id="s", prompt="p", interval="5m", forever=True)["id"]
    await settle()
    for _ in range(4):
        assert db.get_agent_job(plain)["next_run_at"] - c.now() == 300
        await c.advance(300)
    await m.close()


@pytest.mark.parametrize("raw", ["yes", 1, {"dwell": 0}, {"max_factor": 65}, {"max_factor": True}, {"factor": 2}])
async def test_an_invalid_idle_backoff_is_off_and_says_so(tmp_path, monkeypatch, raw):
    c, db, _, m = mk(tmp_path, monkeypatch, CountingRunner(extra=IDLE))
    job = add(m, {"idle_backoff": raw})
    m.start(job)
    await settle()
    for _ in range(3):
        assert db.get_agent_job(job)["next_run_at"] - c.now() == 300
        await c.advance(300)
    assert "idle backoff is off, its setting is invalid" in m.log_path(job).read_text()
    assert "idle backoff off (" in _detail(m.get(job), c.now(), "log")
    await m.close()
