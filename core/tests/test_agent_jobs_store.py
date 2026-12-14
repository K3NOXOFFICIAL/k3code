"""Store layer of the background agent jobs: the ``agent_jobs`` table of AutomationDB.

Not the cron ``jobs`` table (JobScheduler): that one keeps its own rows and run history."""

from __future__ import annotations

import sqlite3

import pytest

from k3code.automation.store import AutomationDB


@pytest.fixture
def db(tmp_path):
    d = AutomationDB(tmp_path / "automation.db")
    yield d
    d.close()


def test_round_trip_decodes_json_columns(db):
    job = db.create_agent_job(
        name="nightly",
        session_id="s1",
        prompt="keep going",
        interval="5m",
        mode="interval",
        forever=True,
        caps={"max_ticks": 10, "max_turns": 3},
        budget={"usd": 1.5},
        spent={"usd": 0.25, "tokens": 900},
        allow=["Bash(git status)", "Read"],
        cwd="/work",
        model="m1",
        permission_mode="accept-edits",
    )

    got = db.get_agent_job(job["id"])

    assert got == job
    assert got["caps"] == {"max_ticks": 10, "max_turns": 3}
    assert got["budget"] == {"usd": 1.5}
    assert got["spent"] == {"usd": 0.25, "tokens": 900}
    assert got["allow"] == ["Bash(git status)", "Read"]
    assert got["interval"] == "5m"
    assert got["state"] == "active"
    assert got["ticks"] == 0
    assert got["error_streak"] == 0
    assert got["guard_count"] == 0
    assert got["created_at"] > 0
    assert db.get_agent_job("nope") is None


def test_defaults_for_a_minimal_job(db):
    job = db.create_agent_job(name="min", session_id="s", prompt="p", mode="continuous")

    assert job["interval"] is None
    assert job["forever"] in (0, False)
    assert job["caps"] == {} and job["budget"] == {} and job["spent"] == {} and job["allow"] == []
    assert job["next_run_at"] is None and job["last_tick_at"] is None
    assert len(job["id"]) == 8


def test_update_encodes_json_and_list_filters_by_state(db):
    a = db.create_agent_job(name="a", session_id="s", prompt="p", mode="continuous")
    b = db.create_agent_job(name="b", session_id="s", prompt="p", mode="continuous")

    db.update_agent_job(a["id"], state="paused", spent={"usd": 2.0}, ticks=4, last_result="ok")

    got = db.get_agent_job(a["id"])
    assert got["state"] == "paused" and got["spent"] == {"usd": 2.0} and got["ticks"] == 4
    assert [j["id"] for j in db.list_agent_jobs()] == [a["id"], b["id"]]
    assert [j["id"] for j in db.list_agent_jobs(state="paused")] == [a["id"]]
    assert db.list_agent_jobs(state="done") == []


def test_update_rejects_an_unknown_column(db):
    a = db.create_agent_job(name="a", session_id="s", prompt="p", mode="continuous")

    with pytest.raises(ValueError, match="bogus"):
        db.update_agent_job(a["id"], bogus=1)


def test_delete_returns_whether_a_row_went(db):
    a = db.create_agent_job(name="a", session_id="s", prompt="p", mode="continuous")

    assert db.delete_agent_job(a["id"]) is True
    assert db.delete_agent_job(a["id"]) is False
    assert db.get_agent_job(a["id"]) is None


def test_names_are_unique(db):
    a = db.create_agent_job(name="dup", session_id="s", prompt="p", mode="continuous")
    b = db.create_agent_job(name="other", session_id="s", prompt="p", mode="continuous")

    with pytest.raises(ValueError, match="dup"):
        db.create_agent_job(name="dup", session_id="s2", prompt="p", mode="continuous")
    with pytest.raises(ValueError, match="dup"):
        db.update_agent_job(b["id"], name="dup")

    assert [j["id"] for j in db.list_agent_jobs()] == [a["id"], b["id"]]
    assert db.get_agent_job(b["id"])["name"] == "other"


def test_ref_exact_id_wins_over_a_name_that_equals_another_ids_prefix(db):
    target = db.create_agent_job(id="abcd1234", name="first", session_id="s", prompt="p", mode="continuous")
    db.create_agent_job(id="ffff0000", name="abcd1234", session_id="s", prompt="p", mode="continuous")

    assert db.resolve_agent_job_ref("abcd1234")["id"] == target["id"]


def test_ref_exact_name_beats_a_prefix_match(db):
    db.create_agent_job(id="11111111", name="deploy-prod", session_id="s", prompt="p", mode="continuous")
    exact = db.create_agent_job(id="22222222", name="deploy", session_id="s", prompt="p", mode="continuous")

    assert db.resolve_agent_job_ref("deploy")["id"] == exact["id"]


def test_ref_unique_prefix_of_id_or_name(db):
    a = db.create_agent_job(id="a1b2c3d4", name="alpha", session_id="s", prompt="p", mode="continuous")
    b = db.create_agent_job(id="e5f6a7b8", name="beta", session_id="s", prompt="p", mode="continuous")

    assert db.resolve_agent_job_ref("a1b2")["id"] == a["id"]
    assert db.resolve_agent_job_ref("be")["id"] == b["id"]
    # one row reached through both its id and its name is still one candidate
    c = db.create_agent_job(id="cafe0000", name="cafe-run", session_id="s", prompt="p", mode="continuous")
    assert db.resolve_agent_job_ref("cafe")["id"] == c["id"]


def test_ref_ambiguous_prefix_lists_the_candidates(db):
    db.create_agent_job(id="aa000001", name="build-a", session_id="s", prompt="p", mode="continuous")
    db.create_agent_job(id="bb000002", name="build-b", session_id="s", prompt="p", mode="continuous")

    with pytest.raises(ValueError) as exc:
        db.resolve_agent_job_ref("build")

    msg = str(exc.value)
    assert "aa000001" in msg and "build-a" in msg and "bb000002" in msg and "build-b" in msg


def test_ref_unknown_raises_key_error(db):
    db.create_agent_job(name="a", session_id="s", prompt="p", mode="continuous")

    with pytest.raises(KeyError):
        db.resolve_agent_job_ref("zzz")
    with pytest.raises(KeyError):
        db.resolve_agent_job_ref("")


def test_opening_a_database_from_before_the_table_adds_it(tmp_path):
    path = tmp_path / "automation.db"
    old = sqlite3.connect(path)
    old.executescript(
        """
        CREATE TABLE loops (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, prompt TEXT NOT NULL, schedule TEXT,
            self_paced INTEGER NOT NULL DEFAULT 0, times INTEGER, until_cond TEXT,
            max_ticks INTEGER NOT NULL DEFAULT 50, ticks INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'active', next_run_at REAL, last_run_at REAL, created_at REAL NOT NULL,
            cwd TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', last_result TEXT NOT NULL DEFAULT '',
            stop_reason TEXT NOT NULL DEFAULT '');
        INSERT INTO loops (id, session_id, prompt, created_at) VALUES ('oldloop1', 's', 'p', 1.0);
        """
    )
    old.commit()
    old.close()

    db = AutomationDB(path)
    try:
        assert db.get("loops", "oldloop1")["prompt"] == "p"
        job = db.create_agent_job(name="new", session_id="s", prompt="p", mode="continuous", caps={"x": 1})
        assert db.get_agent_job(job["id"])["caps"] == {"x": 1}
    finally:
        db.close()


def test_prune_runs_keeps_runs_owned_by_an_agent_job(db):
    job = db.create_agent_job(name="live", session_id="s", prompt="p", mode="continuous")
    db.insert("job_runs", owner=job["id"], owner_kind="agent_job", started_at=1.0, session_id="run-live")
    db.insert("job_runs", owner="gone0000", owner_kind="agent_job", started_at=1.0, session_id="run-orphan")

    dropped = db.prune_runs(now=10.0)

    assert dropped == ["run-orphan"]
    assert [r["owner"] for r in db.runs(job["id"])] == [job["id"]]


def test_deny_rules_round_trip_and_default_empty(db):
    plain = db.create_agent_job(name="plain", session_id="s", prompt="p", mode="continuous")
    job = db.create_agent_job(name="d", session_id="s", prompt="p", mode="continuous", deny=["Bash(rm *)"])

    assert plain["deny"] == []
    assert db.get_agent_job(job["id"])["deny"] == ["Bash(rm *)"]
    db.update_agent_job(job["id"], deny=["Read(.env)"])
    assert db.get_agent_job(job["id"])["deny"] == ["Read(.env)"]


def test_an_older_database_without_the_deny_column_gains_it_and_keeps_its_rows(tmp_path):
    path = tmp_path / "automation.db"
    first = AutomationDB(path)
    first.create_agent_job(name="old", session_id="s", prompt="p", mode="continuous", allow=["Read"])
    first.close()
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE agent_jobs DROP COLUMN deny")  # what a database made before the column looks like
    raw.commit()
    raw.close()

    reopened = AutomationDB(path)
    try:
        old = reopened.resolve_agent_job_ref("old")
        assert old["deny"] == [] and old["allow"] == ["Read"]
        reopened.update_agent_job(old["id"], deny=["Bash(rm *)"])
        assert reopened.get_agent_job(old["id"])["deny"] == ["Bash(rm *)"]
    finally:
        reopened.close()


def test_an_older_database_without_the_yolo_ok_column_gains_it_off(tmp_path):
    path = tmp_path / "automation.db"
    first = AutomationDB(path)
    first.create_agent_job(name="old", session_id="s", prompt="p", mode="continuous")
    first.close()
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE agent_jobs DROP COLUMN yolo_ok")  # what a database made before the column looks like
    raw.commit()
    raw.close()

    reopened = AutomationDB(path)
    try:
        old = reopened.resolve_agent_job_ref("old")
        assert old["yolo_ok"] == 0
        reopened.update_agent_job(old["id"], yolo_ok=1)
        assert reopened.get_agent_job(old["id"])["yolo_ok"] == 1
    finally:
        reopened.close()


def test_guard_columns_round_trip_and_default_to_none(db):
    plain = db.create_agent_job(name="plain", session_id="s", prompt="p", mode="continuous")
    guarded = db.create_agent_job(
        name="g",
        session_id="",
        prompt="p",
        mode="interval",
        description="one line",
        guards={"gate": "true", "allowed_paths": ["notes/**"]},
        session_policy="fresh",
    )

    assert (plain["guards"], plain["description"], plain["session_policy"]) == ({}, "", "continue")
    got = db.get_agent_job(guarded["id"])
    assert got["guards"] == {"gate": "true", "allowed_paths": ["notes/**"]}
    assert (got["description"], got["session_policy"]) == ("one line", "fresh")


# agent_jobs as the version before the guard columns made it
_OLD_AGENT_JOBS = """
CREATE TABLE agent_jobs (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL, prompt TEXT NOT NULL, interval TEXT,
    mode TEXT NOT NULL DEFAULT 'interval', forever INTEGER NOT NULL DEFAULT 0, caps TEXT NOT NULL DEFAULT '{}',
    budget TEXT NOT NULL DEFAULT '{}', spent TEXT NOT NULL DEFAULT '{}', state TEXT NOT NULL DEFAULT 'active',
    cwd TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', permission_mode TEXT NOT NULL DEFAULT '',
    allow TEXT NOT NULL DEFAULT '[]', deny TEXT NOT NULL DEFAULT '[]', yolo_ok INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    last_tick_at REAL, next_run_at REAL, ticks INTEGER NOT NULL DEFAULT 0, stop_reason TEXT NOT NULL DEFAULT '',
    last_result TEXT NOT NULL DEFAULT '',
    guard_hash TEXT NOT NULL DEFAULT '', guard_count INTEGER NOT NULL DEFAULT 0,
    error_streak INTEGER NOT NULL DEFAULT 0,
    request_key TEXT NOT NULL DEFAULT '', request_params TEXT NOT NULL DEFAULT '{}');
INSERT INTO agent_jobs (id, name, session_id, prompt, mode, allow, created_at)
    VALUES ('oldjob01', 'old', 's', 'p', 'continuous', '["Read"]', 1.0);
"""


def test_an_older_database_gains_the_guard_columns_once_and_keeps_its_rows(tmp_path):
    path = tmp_path / "automation.db"
    raw = sqlite3.connect(path)
    raw.executescript(_OLD_AGENT_JOBS)
    raw.commit()
    raw.close()

    first = AutomationDB(path)
    columns = [r["name"] for r in first._db.execute("PRAGMA table_info(agent_jobs)")]
    old = first.resolve_agent_job_ref("old")
    first.close()
    second = AutomationDB(path)  # the second migration is a no-op
    try:
        assert {"description", "guards", "session_policy"} <= set(columns)
        assert [r["name"] for r in second._db.execute("PRAGMA table_info(agent_jobs)")] == columns
        assert second.resolve_agent_job_ref("old") == old
        assert (old["guards"], old["description"], old["session_policy"]) == ({}, "", "continue")
        assert old["allow"] == ["Read"] and old["prompt"] == "p"
        second.update_agent_job("oldjob01", guards={"gate": "true"})
        assert second.get_agent_job("oldjob01")["guards"] == {"gate": "true"}
    finally:
        second.close()
