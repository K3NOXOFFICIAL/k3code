"""Safe job retries: request keys, resume that inspects first, the /jobs create --plan dry run, the tick reader."""

from __future__ import annotations

import shlex
import sqlite3

import pytest

from k3code.automation.jobs import RequestKeyConflict
from k3code.automation.runner import RunResult
from k3code.automation.store import AutomationDB
from k3code.commands.jobs import JobsUsageError, parse_bg, parse_create
from test_auto_jobs import CountingRunner, mk, settle
from test_cmd_jobs import gateway, jobs

# ── manager: request keys ──


async def test_same_key_and_params_return_the_same_job_without_a_second_row(tmp_path, monkeypatch):
    _, db, r, m = mk(tmp_path, monkeypatch)
    first = m.create(session_id="s1", prompt="p", interval="5m", request_key="k1")
    await settle()
    again = m.create(session_id="s2", prompt="p", interval="5m", request_key="k1")
    await settle()
    assert again["id"] == first["id"] and len(m.list()) == 1
    assert {p["session_id"] for p in r.prompts} == {"s1"}  # the retry never ticked its own session
    await m.close()


async def test_same_key_with_changed_params_is_a_clear_conflict_and_changes_nothing(tmp_path, monkeypatch):
    _, db, _, m = mk(tmp_path, monkeypatch)
    first = m.create(session_id="s1", prompt="p", interval="5m", max_turns=3, request_key="k1")
    with pytest.raises(RequestKeyConflict) as exc:
        m.create(session_id="s2", prompt="other", interval="5m", max_turns=9, request_key="k1")
    msg = str(exc.value)
    assert "k1" in msg and first["name"] in msg and "prompt" in msg and "max_turns" in msg and "interval" not in msg
    assert [j["id"] for j in m.list()] == [first["id"]] and m.get(first["id"])["prompt"] == "p"
    await m.close()


async def test_a_job_without_a_key_never_dedups_and_other_keys_are_independent(tmp_path, monkeypatch):
    _, _, _, m = mk(tmp_path, monkeypatch)
    ids = {
        m.create(session_id="s", prompt="p", interval="5m")["id"],
        m.create(session_id="s", prompt="p", interval="5m")["id"],
        m.create(session_id="s", prompt="p", interval="5m", request_key="a")["id"],
        m.create(session_id="s", prompt="p", interval="5m", request_key="b")["id"],
    }
    assert len(ids) == 4
    await m.close()


async def test_a_removed_job_frees_its_key(tmp_path, monkeypatch):
    _, _, _, m = mk(tmp_path, monkeypatch)
    first = m.create(session_id="s", prompt="p", interval="5m", request_key="k")
    m.remove(first["id"])
    assert m.create(session_id="s", prompt="changed", interval="5m", request_key="k")["id"] != first["id"]
    await m.close()


def test_a_database_from_before_request_keys_gets_the_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE agent_jobs (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL, "
        "prompt TEXT NOT NULL, created_at REAL NOT NULL)"
    )
    con.execute("INSERT INTO agent_jobs VALUES ('a','n','s','p',1.0)")
    con.commit()
    con.close()
    db = AutomationDB(path)
    assert db.get_agent_job("a")["request_key"] == "" and db.find_agent_job_by_request("") is None
    db.close()


# ── manager: plan (dry run) ──


async def test_plan_validates_and_previews_but_creates_nothing(tmp_path, monkeypatch):
    c, db, r, m = mk(tmp_path, monkeypatch)
    preview = m.plan(prompt="p", name="nightly", interval="5m", max_turns=7, budget_usd=2.0, request_key="k")
    await settle()
    assert preview["mode"] == "interval" and preview["caps"] == {"max_turns": 7} and preview["budget"]["usd"] == 2.0
    assert preview["name"] == "nightly" and preview["request"] == "new"
    assert m.list() == [] and r.prompts == [] and not m.jobs_dir().exists()
    with pytest.raises(ValueError, match="turn"):
        m.plan(prompt="p", max_turns=0)
    await m.close()


async def test_plan_reports_an_existing_key_and_a_conflict(tmp_path, monkeypatch):
    _, _, _, m = mk(tmp_path, monkeypatch)
    row = m.create(session_id="s", prompt="p", interval="5m", request_key="k")
    same = m.plan(prompt="p", interval="5m", request_key="k")
    assert same["request"] == "exists" and same["job"] == row["id"]
    with pytest.raises(RequestKeyConflict):
        m.plan(prompt="changed", interval="5m", request_key="k")
    assert len(m.list()) == 1
    await m.close()


# ── manager: inspect / resume ──


async def test_inspect_reports_last_tick_held_and_a_pending_kill(tmp_path, monkeypatch):
    held = RunResult(status="completed", text="", extra={"held": True}, error="halted")
    _, db, _, m = mk(tmp_path, monkeypatch, CountingRunner([held]))
    row = m.create(session_id="s", prompt="p", interval="5m")
    await settle()
    info = m.inspect(row["id"])
    assert info["state"] == "active" and info["ticks"] == 0 and info["held"] is True
    assert info["last_run"]["status"] == "held" and info["kill_pending"] is False
    m.pause(row["id"])
    m.kill_path(row["id"]).write_text("")
    assert m.inspect(row["id"])["kill_pending"] is True
    await m.close()


async def test_resume_refuses_while_a_kill_file_waits_and_starts_once_it_is_gone(tmp_path, monkeypatch):
    _, db, r, m = mk(tmp_path, monkeypatch)
    row = m.create(session_id="s", prompt="p", interval="5m", max_turns=2)
    await settle()
    m.pause(row["id"])
    m.jobs_dir().mkdir(parents=True, exist_ok=True)
    m.kill_path(row["id"]).write_text("")
    assert m.resume(row["id"])["state"] == "paused"  # inspected first: nothing was retried
    m.kill_path(row["id"]).unlink()
    assert m.resume(row["id"])["state"] == "active"
    await m.close()


# ── manager: tick reader ──


async def test_ticks_reader_returns_recorded_ticks_oldest_first_and_changes_nothing(tmp_path, monkeypatch):
    _, db, _, m = mk(tmp_path, monkeypatch)
    row = m.create(session_id="s", prompt="p", max_turns=3)
    await settle()
    assert m.get(row["id"])["state"] == "done"
    before = (db.rows("job_runs"), db.rows("agent_jobs"))
    ticks = m.ticks(row["id"])
    assert [t["summary"] for t in ticks] == ["reply 0", "reply 1", "reply 2"]
    assert all(t["status"] == "completed" and t["finished_at"] is not None for t in ticks)
    assert [t["summary"] for t in m.ticks(row["id"], limit=2)] == ["reply 1", "reply 2"]  # the newest two
    assert (db.rows("job_runs"), db.rows("agent_jobs")) == before
    with pytest.raises(KeyError):
        m.ticks("nope")
    await m.close()


# ── parser ──


def test_parser_takes_request_key_and_plan_and_bg_refuses_them():
    spec = parse_create(shlex.split("--request-key abc --plan do it"))
    assert spec.request_key == "abc" and spec.plan is True and spec.prompt == "do it"
    assert parse_create(shlex.split("do it")).plan is False
    with pytest.raises(JobsUsageError, match="--plan"):
        parse_bg(["--plan"])
    with pytest.raises(JobsUsageError, match="--request-key"):
        parse_bg(["--request-key", "x"])


# ── the command ──


async def test_create_with_a_request_key_is_idempotent_and_conflicts_loudly(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    out = await jobs(server, "create --name nightly --interval 5m --request-key k1 tidy up")
    assert "started" in out
    sessions = set(server.live)
    again = await jobs(server, "create --name nightly --interval 5m --request-key k1 tidy up")
    assert "already exists" in again and "nightly" in again and len(m.list()) == 1
    assert set(server.live) == sessions  # the retry made no session
    clash = await jobs(server, "create --name nightly --interval 5m --request-key k1 something else")
    assert "k1" in clash and "prompt" in clash and len(m.list()) == 1 and set(server.live) == sessions
    await m.close()


async def test_create_plan_prints_a_preview_and_creates_no_job_and_no_session(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    before = set(server.live)
    out = await jobs(server, "create --plan --name nightly --interval 5m --max-turns 4 --request-key k tidy up")
    assert "Plan" in out and "nothing was created" in out and "nightly" in out and "max 4 turns" in out
    assert m.list() == [] and set(server.live) == before
    bad = await jobs(server, "create --plan --interval nonsense tidy up")
    assert "/jobs create:" in bad and m.list() == []
    await m.close()


async def test_resume_shows_the_last_tick_and_stops_at_a_pending_kill(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    await jobs(server, "create --name nightly --interval 5m tidy up")
    await jobs(server, "pause nightly")
    row = m.get("nightly")
    db = m.db
    run = db.insert("job_runs", owner=row["id"], owner_kind="agent_job", started_at=1.0)
    db.update("job_runs", run, status="failed", finished_at=2.0, error="boom")
    m.jobs_dir().mkdir(parents=True, exist_ok=True)
    m.kill_path(row["id"]).write_text("")
    blocked = await jobs(server, "resume nightly")
    assert "KILL" in blocked and "failed" in blocked and m.get("nightly")["state"] == "paused"
    m.kill_path(row["id"]).unlink()
    ok = await jobs(server, "resume nightly")
    assert "active" in ok and "last tick" in ok and "failed" in ok and m.get("nightly")["state"] == "active"
    await m.close()


async def test_ticks_command_lists_recorded_ticks(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    await jobs(server, "create --name nightly --interval 5m tidy up")
    row = m.get("nightly")
    for i, status in enumerate(["completed", "failed"]):
        run = m.db.insert("job_runs", owner=row["id"], owner_kind="agent_job", started_at=10.0 + i)
        m.db.update("job_runs", run, status=status, finished_at=11.0 + i, summary=f"did step {i}", error="")
    out = await jobs(server, "ticks nightly")
    assert "did step 0" in out and "did step 1" in out and out.index("did step 0") < out.index("did step 1")
    assert "did step 0" not in await jobs(server, "ticks -n 1 nightly")
    assert "No job matches" in await jobs(server, "ticks nope")
    await m.close()
