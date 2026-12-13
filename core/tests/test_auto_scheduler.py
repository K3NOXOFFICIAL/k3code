import asyncio
import json
import sqlite3

import pytest

from auto_helpers import FakeRunner, clock, make_db
from k3code.automation.cronexpr import parse_schedule
from k3code.automation.retry_policy import classify_failure, plan_unreachable_retry
from k3code.automation.runner import RunResult
from k3code.automation.scheduler import BUSY_WAIT_S, JobScheduler, format_jobs
from k3code.automation.store import AutomationDB
from k3code.errors import AllProvidersUnreachable

UNREACH = RunResult(status="failed", error="all provider entries are unreachable", failure_kind="unreachable")
OK = RunResult(status="completed", text="done", api_calls=2)


def mk(tmp_path, results, **kw):
    c, db, r = clock(), make_db(tmp_path), FakeRunner(results)
    s = JobScheduler(db, r, c, **kw)
    s.start()
    return c, db, r, s


async def test_every_minute_two_runs_with_history(tmp_path):
    c, db, r, s = mk(tmp_path, [OK])
    job = s.add(prompt="say hi", schedule="* * * * *", name="hi", cwd="/tmp")
    await c.advance(61)
    await c.advance(60)
    runs = db.runs(job["id"])
    assert [x["status"] for x in runs] == ["completed", "completed"]
    assert r.prompts[0]["mode"] == "auto" and r.prompts[0]["cwd"] == "/tmp"
    assert db.get("jobs", job["id"])["run_count"] == 2
    assert any("cron “hi” completed" in n[0] for n in r.notes)
    await s.close()


async def test_a_restart_mid_run_does_not_rerun_the_job(tmp_path):
    """next_run_at only advanced when the run finished: a daemon restart mid-run found the job still due and ran it
    again at once."""
    c, db = clock(), make_db(tmp_path)
    release = asyncio.Event()

    class SlowRunner(FakeRunner):
        async def run_prompt(self, prompt, **kw):
            self.prompts.append({"prompt": prompt, **kw})
            await release.wait()
            return OK

    r = SlowRunner()
    s = JobScheduler(db, r, c)
    s.start()
    job = s.add(prompt="p", schedule="*/10 * * * *", name="j")
    due = db.get("jobs", job["id"])["next_run_at"]
    await c.advance(due - c.now() + 1)
    for _ in range(100):
        if r.prompts:
            break
        await asyncio.sleep(0.01)
    assert len(r.prompts) == 1 and db.get("jobs", job["id"])["next_run_at"] > c.now()  # advanced at start
    await s.close()  # the daemon dies mid-run
    r2 = FakeRunner([OK])
    s2 = JobScheduler(db, r2, c)
    s2.start()
    await c.advance(5)
    assert r2.prompts == []
    await s2.close()


async def test_pause_resume_rm_run_now(tmp_path):
    c, db, r, s = mk(tmp_path, [OK])
    job = s.add(prompt="p", schedule="5m", name="j")
    assert s.pause("j")
    await c.advance(1200)
    assert len(r.prompts) == 0
    assert s.resume(job["id"][:4])
    assert s.run_now("j")
    await c.advance(1)
    assert len(r.prompts) == 1  # manual run
    await c.advance(300)
    assert len(r.prompts) == 2
    assert s.remove("j") and s.find("j") is None
    await s.close()


async def test_unreachable_retry_ladder_5_15_30(tmp_path):
    c, db, r, s = mk(tmp_path, [UNREACH, UNREACH, UNREACH, UNREACH, OK])
    job = s.add(prompt="p", schedule="0 0 * * *", name="nightly")
    t0 = job["next_run_at"]
    await c.advance(t0 - c.now() + 1)  # first (failed) fire
    assert len(r.prompts) == 1
    j = db.get("jobs", job["id"])
    assert j["retry"]["attempt"] == 1 and j["next_run_at"] == t0 + 300
    assert db.runs(job["id"])[0]["status"] == "retrying"
    assert not any("failed" in n[0] for n in r.notes)  # notice suppressed while a retry is pending
    await c.advance(298)
    assert len(r.prompts) == 1
    await c.advance(2)
    assert len(r.prompts) == 2  # +5m
    await c.advance(900 + 1)
    assert len(r.prompts) == 3  # +15m
    await c.advance(1800 + 1)
    assert len(r.prompts) == 4  # +30m
    j = db.get("jobs", job["id"])
    assert j["retry"] is None  # exhausted → natural schedule
    assert j["next_run_at"] > c.now() + 3600
    assert any("failed" in n[0] for n in r.notes)
    await s.close()


async def test_retry_ladder_resets_after_reaching_model(tmp_path):
    c, db, r, s = mk(tmp_path, [UNREACH, OK])
    job = s.add(prompt="p", schedule="0 0 * * *", name="n")
    await c.advance(job["next_run_at"] - c.now() + 1)
    assert db.get("jobs", job["id"])["retry"]["attempt"] == 1
    await c.advance(301)
    assert db.get("jobs", job["id"])["retry"] is None
    await s.close()


def test_plan_ladder_and_natural_wins():
    assert plan_unreachable_retry(None, 0, 10_000)["at"] == 300
    assert plan_unreachable_retry({"attempt": 2}, 0, 10_000)["at"] == 1800
    assert plan_unreachable_retry({"attempt": 3}, 0, 10_000) is None
    assert plan_unreachable_retry(None, 0, 100) is None  # next natural fire comes before the rung


async def test_zero_api_call_guard(tmp_path):
    # network-looking failure *after* the model was reached must not use the ladder
    partial = RunResult(status="failed", error="connection reset", failure_kind="unreachable", api_calls=3)
    c, db, r, s = mk(tmp_path, [partial])
    job = s.add(prompt="p", schedule="0 0 * * *", name="n")
    await c.advance(job["next_run_at"] - c.now() + 1)
    assert db.get("jobs", job["id"])["retry"] is None
    await s.close()


async def test_quota_hold_parks_until_reset(tmp_path):
    quota = RunResult(
        status="failed", error="429 quota exhausted, retry after 7200s", failure_kind="quota", retry_after=7200
    )
    c, db, r, s = mk(tmp_path, [quota, OK])
    job = s.add(prompt="p", schedule="*/10 * * * *", name="q")
    await c.advance(job["next_run_at"] - c.now() + 1)
    assert len(r.prompts) == 1
    j = db.get("jobs", job["id"])
    assert j["quota_hold_until"] is not None and j["next_run_at"] >= c.now() + 7200
    assert db.runs(job["id"])[0]["status"] == "held"
    await c.advance(3600)
    assert len(r.prompts) == 1  # still parked: no probing
    await c.advance(3700)
    assert len(r.prompts) == 2
    assert db.get("jobs", job["id"])["quota_hold_until"] is None
    await s.close()


async def test_missed_run_within_grace_fires_once_outside_skipped(tmp_path):
    c, db, r, s = mk(tmp_path, [OK])
    job = s.add(prompt="p", schedule="*/5 * * * *", name="m")
    await s.close()  # daemon down
    c._now = job["next_run_at"] + 2 * 3600  # back after 2h: inside the 6h grace
    s2 = JobScheduler(db, r, c)
    s2.start()
    await c.advance(1)
    assert len(r.prompts) == 1  # once, not 24 times
    await c.advance(1)
    assert len(r.prompts) == 1
    await s2.close()
    # now a long outage: 10h > grace → skipped and logged
    c._now = db.get("jobs", job["id"])["next_run_at"] + 10 * 3600
    s3 = JobScheduler(db, r, c)
    s3.start()
    await c.advance(1)
    assert len(r.prompts) == 1
    assert db.runs(job["id"], 1)[0]["status"] == "skipped"
    assert "grace" in db.runs(job["id"], 1)[0]["note"]
    await s3.close()


async def test_offline_job_fires_once_on_recovery(tmp_path):
    online = asyncio.Event()

    async def wait_online():
        await online.wait()

    c, db, r, s = mk(tmp_path, [OK], wait_online=wait_online)
    job = s.add(prompt="p", schedule="* * * * *", name="o")
    await c.advance(600)
    assert len(r.prompts) == 0
    online.set()
    await c.advance(1)
    assert len(r.prompts) == 1
    await s.close()
    assert job


def test_classify_failure():
    assert classify_failure("x", AllProvidersUnreachable())[0] == "unreachable"
    assert classify_failure("HTTP 429: usage limit reached, retry after 3600s") == ("quota", 3600.0)
    assert classify_failure("Connection refused")[0] == "unreachable"
    assert classify_failure("syntax error in script")[0] == "other"


async def test_concurrency_slot_is_used(tmp_path):
    active = 0
    peak = 0
    sem = asyncio.Semaphore(1)

    class Slot:
        async def __aenter__(self):
            await sem.acquire()
            nonlocal active, peak
            active += 1
            peak = max(peak, active)

        async def __aexit__(self, *a):
            nonlocal active
            active -= 1
            sem.release()

    c, db, r, s = mk(tmp_path, [OK], slot=Slot)
    s.add(prompt="a", schedule="* * * * *", name="a")
    s.add(prompt="b", schedule="* * * * *", name="b")
    await c.advance(61)
    assert len(r.prompts) == 2 and peak == 1
    await s.close()


# ── permissions and session continuity ──


def ok(session_id: str) -> RunResult:
    return RunResult(status="completed", text="done", api_calls=1, session_id=session_id)


GONE = RunResult(status="failed", error="session s1 no longer exists", extra={"session_gone": True})


async def test_a_schedule_defaults_to_auto_and_every_fire_continues_one_session(tmp_path):
    c, db, r, s = mk(tmp_path, [ok("s1")])
    job = s.add(prompt="p", schedule="* * * * *", name="j")
    await c.advance(61)
    await c.advance(60)
    assert [p["session_id"] for p in r.prompts] == [None, "s1"]
    assert all((p["permission_mode"], p["yolo_ok"], p["mode"]) == ("auto", False, "auto") for p in r.prompts)
    row = db.get("jobs", job["id"])
    assert (row["mode"], row["yolo_ok"], row["session_id"], row["fresh"]) == ("auto", 0, "s1", 0)
    await s.close()


async def test_a_yolo_schedule_passes_mode_and_acknowledgement_to_the_runner(tmp_path):
    c, db, r, s = mk(tmp_path, [ok("s1")])
    with pytest.raises(ValueError, match="yolo_ok"):
        s.add(prompt="p", schedule="* * * * *", name="bad", permission_mode="yolo")
    assert db.rows("jobs") == []
    job = s.add(prompt="p", schedule="* * * * *", name="wild", permission_mode="yolo", yolo_ok=True)
    assert (db.get("jobs", job["id"])["mode"], db.get("jobs", job["id"])["yolo_ok"]) == ("yolo", 1)
    await c.advance(61)
    assert (r.prompts[0]["permission_mode"], r.prompts[0]["yolo_ok"]) == ("yolo", True)
    assert "perms: [YOLO]" in format_jobs(db, c.now())
    await s.close()


async def test_a_deleted_session_is_replaced_by_a_new_one_in_the_same_fire(tmp_path):
    c, db, r, s = mk(tmp_path, [ok("s1"), GONE, ok("s2")])
    job = s.add(prompt="p", schedule="* * * * *", name="j")
    await c.advance(61)
    await c.advance(60)  # s1 was deleted meanwhile: the fire starts s2 instead of failing
    assert [p["session_id"] for p in r.prompts] == [None, "s1", None]
    assert db.get("jobs", job["id"])["session_id"] == "s2"
    assert [x["status"] for x in db.runs(job["id"])] == ["completed", "completed"]
    await c.advance(60)
    assert r.prompts[-1]["session_id"] == "s2"
    await s.close()


async def test_fresh_starts_a_new_session_every_fire(tmp_path):
    c, db, r, s = mk(tmp_path, [ok("s1"), ok("s2")])
    job = s.add(prompt="p", schedule="* * * * *", name="j", fresh=True)
    await c.advance(61)
    await c.advance(60)
    assert [p["session_id"] for p in r.prompts] == [None, None]
    assert db.get("jobs", job["id"])["session_id"] is None
    assert "perms: auto, fresh" in format_jobs(db, c.now())
    await s.close()


OLD_JOBS_TABLE = """
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, prompt TEXT NOT NULL, schedule TEXT NOT NULL, cwd TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'active', next_run_at REAL, created_at REAL NOT NULL,
    retry TEXT, quota_hold_until REAL, grace_s REAL NOT NULL DEFAULT 21600, last_status TEXT NOT NULL DEFAULT '',
    run_requested INTEGER NOT NULL DEFAULT 0, mode TEXT NOT NULL DEFAULT 'auto', run_count INTEGER NOT NULL DEFAULT 0);
"""


async def test_an_old_store_gains_the_columns_and_its_jobs_keep_working(tmp_path):
    path = tmp_path / "automation.db"
    con = sqlite3.connect(path)
    con.executescript(OLD_JOBS_TABLE)
    con.execute(
        "INSERT INTO jobs (id, name, prompt, schedule, created_at, next_run_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("old1", "old", "p", json.dumps(parse_schedule("* * * * *").to_dict()), 0.0, 1_700_000_030.0),
    )
    con.commit()
    con.close()
    for n in range(2):  # the second open finds every column and changes nothing
        db = AutomationDB(path)
        cols = {r[1] for r in db._db.execute("PRAGMA table_info(jobs)")}
        assert {"yolo_ok", "session_id", "fresh"} <= cols
        row = db.get("jobs", "old1")
        # an old schedule keeps a new session per run (continuing one sends each run the history of all earlier runs);
        # the second open does not reset what changed after the first one
        assert (row["mode"], row["yolo_ok"], row["session_id"], row["fresh"]) == ("auto", 0, None, 1 - n)
        db.update("jobs", "old1", fresh=0)
        db.close()
    c, db, r = clock(), AutomationDB(path), FakeRunner([ok("s9"), ok("s10"), ok("s11")])
    db.update("jobs", "old1", fresh=1)
    s = JobScheduler(db, r, c)
    s.start()
    new = s.add(prompt="q", schedule="* * * * *", name="new")
    await c.advance(61)
    await c.advance(60)
    old_fires = [p["session_id"] for p in r.prompts if p["prompt"] == "p"]
    new_fires = [p["session_id"] for p in r.prompts if p["prompt"] == "q"]
    assert r.prompts[0]["permission_mode"] == "auto" and len(old_fires) >= 2 and set(old_fires) == {None}
    assert db.get("jobs", "old1")["session_id"] is None
    assert new_fires[0] is None and new_fires[1] == db.get("jobs", new["id"])["session_id"] is not None
    await s.close()
    db.close()


def test_cli_schedule_add_takes_yolo_and_fresh(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from k3code.cli import cli

    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    result = CliRunner().invoke(cli, ["schedule", "add", "--cwd", str(tmp_path), "--yolo", "--fresh", "5m", "tidy up"])
    assert result.exit_code == 0, result.output
    assert "permissions [YOLO], a new session every run" in result.output and "YOLO: this job runs" in result.output
    plain = CliRunner().invoke(cli, ["schedule", "add", "--cwd", str(tmp_path), "--name", "plain", "5m", "p"])
    assert "permissions auto, every run continues one session" in plain.output and "YOLO" not in plain.output
    db = AutomationDB(tmp_path / "home" / "automation.db")
    rows = {r["name"]: r for r in db.rows("jobs")}
    db.close()
    assert (rows["tidy up"]["mode"], rows["tidy up"]["yolo_ok"], rows["tidy up"]["fresh"]) == ("yolo", 1, 1)
    assert (rows["plain"]["mode"], rows["plain"]["yolo_ok"], rows["plain"]["fresh"]) == ("auto", 0, 0)


async def test_a_continued_fire_waits_for_a_busy_session_only_so_long_then_is_skipped(tmp_path):
    """A fire that continues a session the user is mid-turn in held an LLM slot for as long as that turn ran (a turn
    stopped at a permission prompt: for ever); now it waits ``BUSY_WAIT_S`` and the run is skipped."""
    busy = RunResult(status="failed", error="session s1 was busy with another turn for 300s", extra={"busy": True})
    c, db, r, s = mk(tmp_path, [ok("s1"), busy, ok("s1")])
    job = s.add(prompt="p", schedule="* * * * *", name="j")
    await c.advance(61)
    await c.advance(60)
    assert [p["busy_wait_s"] for p in r.prompts] == [None, BUSY_WAIT_S]  # a new session cannot be busy
    run = db.runs(job["id"])[0]
    assert run["status"] == "skipped" and "busy with another turn" in run["note"]
    row = db.get("jobs", job["id"])
    assert (row["last_status"], row["session_id"], row["retry"]) == ("skipped", "s1", None)
    assert row["quota_hold_until"] is None
    await c.advance(60)
    assert r.prompts[-1]["session_id"] == "s1" and db.runs(job["id"])[0]["status"] == "completed"
    await s.close()
