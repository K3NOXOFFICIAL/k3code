"""JobManager: background agent jobs (interval and continuous), their guards and restart behaviour."""

from __future__ import annotations

import asyncio
import time

import pytest

from auto_helpers import FakeRunner, clock, make_db
from k3code.automation.jobs import BACKOFF_S, HOLD_RETRY_S, JobManager
from k3code.automation.runner import LOOP_COMPLETE, RunResult


class CountingRunner(FakeRunner):
    """Every tick answers with a different reply (so the loop guard stays quiet) unless ``results`` is scripted."""

    async def run_prompt(self, prompt, **kw):
        i = len(self.prompts)
        scripted = self.results[min(i, len(self.results) - 1)] if self.scripted else None
        await super().run_prompt(prompt, **kw)
        return scripted or RunResult(status="completed", text=f"reply {i}", api_calls=1, extra=dict(self.extra))

    def __init__(self, results=None, extra=None):
        super().__init__(results)
        self.scripted = results is not None
        self.extra = extra or {}


def mk(tmp_path, monkeypatch, runner=None, **kw):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    c = clock()
    db = make_db(tmp_path)
    r = runner or CountingRunner()
    return c, db, r, JobManager(db, r, c, **kw)


async def settle():
    for _ in range(400):
        await asyncio.sleep(0)


def failed(error="boom", **kw):
    return RunResult(status="failed", error=error, failure_kind="other", **kw)


async def test_continuous_resends_at_once_without_advancing_time(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    row = m.create(session_id="s1", prompt="keep going", max_turns=5)
    await settle()
    assert row["mode"] == "continuous"
    assert len(r.prompts) == 5  # the fake clock never moved
    assert r.prompts[0]["session_id"] == "s1" and r.prompts[0]["kind"] == "job_tick"
    assert r.prompts[0]["prompt"].startswith("keep going") and LOOP_COMPLETE in r.prompts[0]["prompt"]
    job = db.get_agent_job(row["id"])
    assert job["state"] == "done" and "max turns (5)" in job["stop_reason"] and job["ticks"] == 5
    assert job["last_tick_at"] == c.now() and job["last_result"] == "reply 4"
    await m.close()


async def test_interval_spacing(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    row = m.create(session_id="s", prompt="p", interval="5m", max_turns=3)
    await settle()
    assert len(r.prompts) == 1  # first tick right away
    await c.advance(299)
    assert len(r.prompts) == 1
    await c.advance(2)
    assert len(r.prompts) == 2
    assert db.get_agent_job(row["id"])["next_run_at"] == pytest.approx(c.now() + 299, abs=2)
    await c.advance(300)
    assert len(r.prompts) == 3 and db.get_agent_job(row["id"])["state"] == "done"
    await c.advance(3000)
    assert len(r.prompts) == 3
    await m.close()


async def test_error_backoff_ladder_and_retry_after_wins_when_longer(tmp_path, monkeypatch):
    runner = CountingRunner([failed(), failed(), failed(retry_after=1000.0), failed()])
    c, db, r, m = mk(tmp_path, monkeypatch, runner)
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    expected = [BACKOFF_S[0], BACKOFF_S[1], 1000.0, BACKOFF_S[3]]  # 5, 15, max(60, 1000), 300
    for i, delay in enumerate(expected):
        job = db.get_agent_job(row["id"])
        assert job["next_run_at"] - c.now() == pytest.approx(delay)
        assert job["error_streak"] == i + 1
        await c.advance(delay - 1)
        assert len(r.prompts) == i + 1  # not early
        await c.advance(1)
        assert len(r.prompts) == i + 2
    await m.close()


async def test_eight_consecutive_failures_fail_the_job(tmp_path, monkeypatch):
    runner = CountingRunner([failed("provider down")])
    c, db, r, m = mk(tmp_path, monkeypatch, runner)
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    for _ in range(12):
        await c.advance(1000)
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == 8
    assert (
        job["state"] == "failed"
        and "8 consecutive failures" in job["stop_reason"]
        and "provider down" in job["stop_reason"]
    )
    assert any("failed" in n[0] for n in r.notes)
    await m.close()


async def test_a_success_resets_the_error_streak(tmp_path, monkeypatch):
    runner = CountingRunner([failed(), failed(), RunResult("completed", "fine"), failed()])
    c, db, r, m = mk(tmp_path, monkeypatch, runner)
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    await c.advance(5)
    await c.advance(15)
    await settle()  # the third tick succeeded; the fourth failed at once: the streak started over (not 3)
    assert db.get_agent_job(row["id"])["error_streak"] == 1
    assert db.get_agent_job(row["id"])["next_run_at"] - c.now() == pytest.approx(BACKOFF_S[0])
    await m.close()


async def test_held_result_is_a_hold_not_a_failure(tmp_path, monkeypatch):
    held = RunResult(status="failed", error="background work is paused", failure_kind="other", extra={"held": True})
    runner = CountingRunner([held, held, RunResult("completed", f"ok\n{LOOP_COMPLETE}")])
    c, db, r, m = mk(tmp_path, monkeypatch, runner)
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    job = db.get_agent_job(row["id"])
    assert job["error_streak"] == 0 and job["ticks"] == 0 and job["state"] == "active"
    assert job["next_run_at"] - c.now() == pytest.approx(HOLD_RETRY_S)
    await c.advance(HOLD_RETRY_S)
    await c.advance(HOLD_RETRY_S)
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == 3 and job["state"] == "done" and job["ticks"] == 1
    await m.close()


async def test_interrupted_tick_waits_before_the_next_request(tmp_path, monkeypatch):
    runner = CountingRunner([RunResult("interrupted"), RunResult("completed", "x")])
    c, db, r, m = mk(tmp_path, monkeypatch, runner)
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == 1 and job["error_streak"] == 0 and job["next_run_at"] > c.now()
    await m.close()


async def test_loop_guard_pauses_after_three_identical_ticks(tmp_path, monkeypatch):
    runner = CountingRunner([RunResult("completed", "same", extra={"tool_calls": ["bash"]})])
    c, db, r, m = mk(tmp_path, monkeypatch, runner)
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == 3
    assert job["state"] == "paused" and job["stop_reason"].startswith("loop_guard")
    assert any("loop_guard" in n[0] for n in r.notes)
    await m.close()


async def test_loop_guard_counts_tool_calls_as_progress(tmp_path, monkeypatch):
    replies = [RunResult("completed", "same", extra={"tool_calls": [f"edit {i}"]}) for i in range(5)]
    replies.append(RunResult("completed", f"same\n{LOOP_COMPLETE}"))
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner(replies))
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    assert db.get_agent_job(row["id"])["state"] == "done" and len(r.prompts) == 6
    await m.close()


@pytest.mark.parametrize(
    ("kwargs", "extra", "why"),
    [
        ({"budget_usd": 1.0}, {"cost_usd": 0.4, "tokens": 10}, "$"),
        ({"max_tokens": 2500}, {"cost_usd": 0.0, "tokens": 1000}, "tokens"),
    ],
)
async def test_budget_trip_pauses_with_reason_budget(tmp_path, monkeypatch, kwargs, extra, why):
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner(extra=extra))
    row = m.create(session_id="s", prompt="p", forever=True, **kwargs)
    await settle()
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == 3  # 3 ticks cross 1.0 USD / 2500 tokens
    assert job["state"] == "paused" and job["stop_reason"].startswith("budget") and why in job["stop_reason"]
    assert job["spent"]["tokens"] == 3 * extra["tokens"]
    assert job["spent"]["usd"] == pytest.approx(3 * extra["cost_usd"])
    await m.close()


@pytest.fixture
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


async def test_daily_budget_pauses_within_one_day(tmp_path, monkeypatch, utc):
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner(extra={"cost_usd": 0.4}))  # clock starts 22:13 UTC
    row = m.create(session_id="s", prompt="p", interval="10m", forever=True, budget_usd=1.0, budget_per="day")
    await settle()
    await c.advance(600)
    assert db.get_agent_job(row["id"])["state"] == "active"  # 0.8 today
    await c.advance(600)
    job = db.get_agent_job(row["id"])
    assert job["state"] == "paused" and "per day" in job["stop_reason"]
    await m.close()


async def test_daily_budget_restarts_at_midnight(tmp_path, monkeypatch, utc):
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner(extra={"cost_usd": 0.4}))
    row = m.create(session_id="s", prompt="p", interval="1h", forever=True, budget_usd=1.0, budget_per="day")
    await settle()
    for _ in range(3):  # ticks at 22:13 (0.4), 23:13 (0.8), 00:13 (a new day: 0.4), 01:13 (0.8)
        await c.advance(3600)
    job = db.get_agent_job(row["id"])
    assert job["state"] == "active"  # 1.6 in all, but only 0.8 today
    assert job["spent"]["usd"] == pytest.approx(1.6) and job["spent"]["day_usd"] == pytest.approx(0.8)
    await m.close()


async def test_loop_complete_marks_done(tmp_path, monkeypatch):
    runner = CountingRunner([RunResult("completed", "working"), RunResult("completed", f"all done\n{LOOP_COMPLETE}")])
    c, db, r, m = mk(tmp_path, monkeypatch, runner)
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == 2 and job["state"] == "done" and LOOP_COMPLETE in job["stop_reason"]
    await m.close()


async def test_a_mention_of_the_sentinel_keeps_the_job_and_a_bare_last_line_ends_it(tmp_path, monkeypatch):
    negated = RunResult("completed", f"Two tests still fail, so I am not ending with {LOOP_COMPLETE}")
    runner = CountingRunner([negated, RunResult("completed", f"all green\n{LOOP_COMPLETE}")])
    c, db, r, m = mk(tmp_path, monkeypatch, runner)
    row = m.create(session_id="s", prompt="p", interval="5m", forever=True)
    await settle()
    assert len(r.prompts) == 1 and db.get_agent_job(row["id"])["state"] == "active"
    await c.advance(301)
    assert len(r.prompts) == 2 and db.get_agent_job(row["id"])["state"] == "done"
    await m.close()


async def test_kill_file_stops_before_the_next_tick(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    row = m.create(session_id="s", prompt="p", interval="5m", forever=True)
    await settle()
    assert len(r.prompts) == 1
    m.jobs_dir().mkdir(parents=True, exist_ok=True)
    m.kill_path(row["id"]).write_text("")
    await c.advance(300)
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == 1 and job["state"] == "stopped" and job["stop_reason"] == "kill"
    assert not m.kill_path(row["id"]).exists()
    await m.close()


async def test_resume_all_after_restart_fires_an_overdue_tick_once(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    live = m.create(session_id="s", prompt="p", name="live", interval="5m", forever=True)
    paused = m.create(session_id="s2", prompt="q", name="held", interval="5m", forever=True)
    await settle()
    m.pause(paused["id"])
    assert len(r.prompts) == 2
    await m.close()  # the daemon goes down
    await c.advance(7200)  # ...and stays down for two hours
    m2 = JobManager(db, r, c)
    assert m2.resume_all() == 1  # only the active job
    await settle()
    assert len(r.prompts) == 3  # one overdue tick, no catch-up for the 24 missed ones
    assert db.get_agent_job(live["id"])["ticks"] == 2
    assert db.get_agent_job(paused["id"])["state"] == "paused" and db.get_agent_job(paused["id"])["ticks"] == 1
    await c.advance(299)
    assert len(r.prompts) == 3
    await c.advance(2)
    assert len(r.prompts) == 4
    await m2.close()


async def test_resume_all_leaves_finished_jobs_alone(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    ids = [m.create(session_id="s", prompt="p", name=f"j{i}", interval="1h", forever=True)["id"] for i in range(4)]
    await settle()
    m.pause(ids[0])
    m.stop(ids[1])
    db.update_agent_job(ids[2], state="done")
    db.update_agent_job(ids[3], state="failed")
    await m.close()
    before = len(r.prompts)
    m2 = JobManager(db, r, c)
    assert m2.resume_all() == 0
    await settle()
    await c.advance(7200)
    assert len(r.prompts) == before
    await m2.close()


async def test_stop_during_backoff_cancels_the_pending_tick(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner([failed()]))
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    assert len(r.prompts) == 1
    out = m.stop(row["name"], "enough")
    assert out["state"] == "stopped" and out["stop_reason"] == "enough" and out["next_run_at"] is None
    await c.advance(5000)
    assert len(r.prompts) == 1
    await m.close()


async def test_pause_and_resume(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    row = m.create(session_id="s", prompt="p", interval="1h", forever=True)
    await settle()
    m.pause(row["id"])
    await c.advance(7200)
    assert len(r.prompts) == 1 and db.get_agent_job(row["id"])["state"] == "paused"
    m.resume(row["id"])
    await settle()
    assert len(r.prompts) == 2 and db.get_agent_job(row["id"])["state"] == "active"
    assert m.resume(row["id"])["state"] == "active"  # resuming an active job is a no-op
    await m.close()


async def test_needs_input_pauses_the_job(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner([RunResult("needs_input", "which file?")]))
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == 1 and job["state"] == "paused" and "needs input" in job["stop_reason"]
    await m.close()


async def test_remove_deletes_the_row_and_cancels_the_task(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    row = m.create(session_id="s", prompt="p", interval="1h", forever=True)
    await settle()
    assert m.remove(row["id"]) is True
    await c.advance(7200)
    assert db.get_agent_job(row["id"]) is None and len(r.prompts) == 1
    await m.close()


async def test_log_and_stored_result_never_hold_a_secret(tmp_path, monkeypatch):
    leaky = RunResult("completed", f"set export OPENAI_API_KEY=FAKE-SECRET-VALUE-0123456789 {LOOP_COMPLETE}")
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner([leaky]))
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    log = m.log_path(row["id"]).read_text()
    assert "tick 1 completed" in log and "FAKE-SECRET-VALUE" not in log
    job = db.get_agent_job(row["id"])
    assert "FAKE-SECRET-VALUE" not in job["last_result"]
    assert m.log_path(row["id"]).stat().st_mode & 0o777 == 0o600
    await m.close()


async def test_tick_failure_text_is_scrubbed_in_the_stop_reason(tmp_path, monkeypatch):
    bad = failed("Authorization: Bearer FAKE-SECRET-VALUE-0123456789abcdef")
    c, db, r, m = mk(tmp_path, monkeypatch, CountingRunner([bad]))
    row = m.create(session_id="s", prompt="p", forever=True)
    await settle()
    for _ in range(12):
        await c.advance(1000)
    job = db.get_agent_job(row["id"])
    assert job["state"] == "failed" and "FAKE-SECRET-VALUE" not in job["stop_reason"]
    assert "FAKE-SECRET-VALUE" not in m.log_path(row["id"]).read_text()
    await m.close()


async def test_wait_online_gates_every_tick(tmp_path, monkeypatch):
    gate = asyncio.Event()

    async def online():
        await gate.wait()

    c, db, r, m = mk(tmp_path, monkeypatch, wait_online=online)
    m.create(session_id="s", prompt="p", max_turns=2)
    await settle()
    assert r.prompts == []
    gate.set()
    await settle()
    assert len(r.prompts) == 2
    await m.close()


def test_create_validates_its_input(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    m = JobManager(make_db(tmp_path), CountingRunner(), clock())
    for kw, msg in [
        ({"prompt": " "}, "prompt"),
        ({"prompt": "p", "forever": True, "max_turns": 3}, "exclude"),
        ({"prompt": "p", "max_turns": 0}, "at least 1"),
        ({"prompt": "p", "mode": "continuous", "interval": "5m"}, "contradicts"),
        ({"prompt": "p", "mode": "interval"}, "contradicts"),
        ({"prompt": "p", "interval": "whenever"}, None),
        ({"prompt": "p", "budget_usd": 0}, "positive"),
        ({"prompt": "p", "budget_usd": 1, "budget_per": "week"}, "period"),
    ]:
        with pytest.raises(ValueError, match=msg):
            m.create(session_id="s", **kw)
    assert m.list() == []


async def test_create_stores_caps_budget_and_names(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    plain = m.create(
        session_id="s",
        prompt="p",
        interval="10m",
        name="nightly",
        allow=["Bash(git status)"],
        deny=["Bash(rm *)"],
    )
    forever = m.create(session_id="s", prompt="p", forever=True, budget_usd=2.5, max_tokens=900, budget_per="day")
    assert plain["caps"] == {"max_turns": 50} and plain["forever"] == 0 and plain["mode"] == "interval"
    assert plain["allow"] == ["Bash(git status)"] and plain["interval"] == "10m"
    assert plain["deny"] == ["Bash(rm *)"]
    assert forever["caps"] == {} and forever["forever"] == 1 and forever["deny"] == []
    assert forever["budget"] == {"usd": 2.5, "tokens": 900, "per": "day"}
    with pytest.raises(ValueError, match="already in use"):
        m.create(session_id="s", prompt="p", name="nightly")
    assert m.get("night")["id"] == plain["id"]  # unique prefix
    await m.close()


async def test_start_restarts_a_done_job_with_a_fresh_turn_count(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    row = m.create(session_id="s", prompt="p", max_turns=2)
    await settle()
    assert db.get_agent_job(row["id"])["state"] == "done" and len(r.prompts) == 2
    m.start(row["id"])
    await settle()
    job = db.get_agent_job(row["id"])
    assert len(r.prompts) == 4 and job["state"] == "done" and job["ticks"] == 2
    await m.close()


async def test_engine_resumes_active_jobs_on_start_and_closes_them_on_stop(tmp_path, monkeypatch):
    from k3code.automation.engine import AutomationEngine
    from m1cmd_helpers import make_server

    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    server, _ = make_server(tmp_path, monkeypatch, ["ok"])
    c, db, r = clock(), make_db(tmp_path), CountingRunner()
    db.create_agent_job(
        name="resumed", session_id="s", prompt="p", mode="continuous", caps={"max_turns": 2}, next_run_at=c.now()
    )
    eng = AutomationEngine(server, clock=c, db=db, runner=r, use_netwatch=False)
    await eng.start()
    await settle()
    assert len(r.prompts) == 2 and r.prompts[0]["kind"] == "job_tick"
    await eng.stop()
    assert eng.agent_jobs._tasks == {}


# ── per-job unattended permissions reach every tick ─────────────────


def _perm_args(prompt: dict) -> tuple:
    return (prompt["permission_mode"], prompt["allow_rules"], prompt["deny_rules"], prompt["yolo_ok"])


async def test_accept_edits_job_passes_its_mode_and_allow_rules_on_every_tick(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    m.create(session_id="s", prompt="p", max_turns=3, permission_mode="accept-edits", allow=["Bash(git status)"])
    await settle()
    assert len(r.prompts) == 3
    for tick in r.prompts:
        assert tick["kind"] == "job_tick"
        assert _perm_args(tick) == ("accept-edits", ["Bash(git status)"], [], False)
    await m.close()


async def test_auto_job_with_deny_rules_passes_them_on_every_tick(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    m.create(session_id="s", prompt="p", max_turns=2, permission_mode="auto", deny=["Bash(rm *)"])
    await settle()
    assert len(r.prompts) == 2
    assert all(_perm_args(t) == ("auto", [], ["Bash(rm *)"], False) for t in r.prompts)
    await m.close()


async def test_a_job_without_permission_settings_runs_in_auto_mode(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    m.create(session_id="s", prompt="p", max_turns=1)
    await settle()
    assert _perm_args(r.prompts[0]) == ("auto", [], [], False)
    await m.close()


async def test_yolo_job_needs_yolo_ok_and_only_then_reaches_run_prompt(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="yolo_ok"):
        m.create(session_id="s", prompt="p", permission_mode="yolo")
    await settle()
    assert r.prompts == [] and db.list_agent_jobs() == []
    row = m.create(session_id="s", prompt="p", max_turns=2, permission_mode="yolo", yolo_ok=True)
    await settle()
    assert row["yolo_ok"] == 1
    assert all(_perm_args(t) == ("yolo", [], [], True) for t in r.prompts) and len(r.prompts) == 2
    await m.close()


async def test_an_invalid_permission_request_is_rejected_at_create(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="not allowed unattended"):
        m.create(session_id="s", prompt="p", permission_mode="plan")
    with pytest.raises(ValueError, match="invalid deny rule"):
        m.create(session_id="s", prompt="p", deny=["nopattern"])
    assert db.list_agent_jobs() == []
    await m.close()
