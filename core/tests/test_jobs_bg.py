"""/jobs bg and /jobs attach: the session moves to the daemon (released here first), attach, queued prompts."""

from __future__ import annotations

import asyncio
import shlex

import pytest

from k3code.automation.server_runner import ServerRunner
from k3code.commands.jobs import ADOPT_PROMPT, JobsUsageError, parse_bg, parse_create
from test_autonomy_gateway import call
from test_cmd_jobs import gateway, jobs

FLAGS = (
    "--name night --interval 5m --max-turns 4 --budget-usd 1.5 --budget-per day --cwd /w --model m1 "
    "--mode accept-edits --allow Read"
)


async def tui(tmp_path, monkeypatch):
    """The TUI's own gateway: no daemon socket; the fake automation engine binds no loop to any session."""
    server, m, c = await gateway(tmp_path, monkeypatch, daemon=False)
    server.automation.bound_to = lambda sid: False
    return server, m, c


def daemon_is(monkeypatch, up: bool, warnings=()):
    monkeypatch.setattr("k3code.service.daemon_reachable", lambda *a, **k: up)
    monkeypatch.setattr("k3code.service.jobs_prereq_warnings", lambda *a, **k: list(warnings))


# ── parser: the flags are the ones /jobs create has ──


def test_bg_flags_parse_exactly_like_create_and_the_prompt_is_the_default():
    spec, ref = parse_bg(shlex.split(FLAGS))
    assert ref == "" and spec.prompt == ADOPT_PROMPT
    expected = parse_create([*shlex.split(FLAGS), ADOPT_PROMPT])
    assert spec == expected
    assert parse_bg(["--forever"])[0].forever is True


def test_bg_takes_one_ref_and_no_flags_with_it():
    assert parse_bg(["nightly"]) == (parse_bg([])[0], "nightly")
    with pytest.raises(JobsUsageError, match="one job"):
        parse_bg(["a", "b"])
    with pytest.raises(JobsUsageError, match="flags only apply"):
        parse_bg(["--forever", "nightly"])
    with pytest.raises(JobsUsageError, match="--mode yolo"):
        parse_bg(["--mode", "yolo"])  # the create rules hold


# ── bg from a process that is not the daemon (the TUI's own gateway) ──


async def test_without_a_daemon_bg_refuses_changes_nothing_and_names_the_prerequisites(tmp_path, monkeypatch):
    server, m, _ = await tui(tmp_path, monkeypatch)
    daemon_is(monkeypatch, False, ["run: loginctl enable-linger me"])
    sid = server.session.session_id
    out = await jobs(server, "bg --name x")
    assert "no k3code daemon is running" in out and "Nothing was changed" in out and "enable-linger" in out
    assert sid in server.live and server.session.session_id == sid and m.list() == []
    await m.close()


async def test_bg_releases_the_session_here_before_the_daemon_may_tick_it(tmp_path, monkeypatch):
    server, m, _ = await tui(tmp_path, monkeypatch)
    daemon_is(monkeypatch, True)
    sid = server.session.session_id
    server.session.stored.messages.append({"role": "user", "content": "build the thing"})
    seen = {}

    async def fake_daemon(command, **kw):
        # at the moment the daemon is told, this process must no longer hold the session
        seen.update(command=command, live_here=sid in server.live, stored=server.store.get(sid))
        return "Job night (abc12345) runs in the daemon"

    monkeypatch.setattr("k3code.daemon.slash_via_daemon", fake_daemon)
    reply = await call(server, "slash.exec", {"command": "jobs bg --name night --interval 5m"})
    assert seen["live_here"] is False
    assert shlex.split(seen["command"]) == ["jobs", "adopt", sid, "--name", "night", "--interval", "5m"]
    assert [x["content"] for x in seen["stored"].messages] == ["build the thing"]  # persisted for the daemon
    fresh = reply["new_session_id"]
    assert fresh != sid and fresh in server.live and "runs in the daemon" in reply["output"]
    assert m.list() == []  # the row is the daemon's to create, not this process's
    await m.close()


async def test_a_running_turn_blocks_bg_and_the_session_stays_here(tmp_path, monkeypatch):
    server, m, _ = await tui(tmp_path, monkeypatch)
    daemon_is(monkeypatch, True)
    sid = server.session.session_id
    server.session.turn_task = asyncio.get_running_loop().create_task(asyncio.Event().wait())
    called = []

    async def fake_daemon(command, **kw):
        called.append(command)
        return "Job x (1) runs"

    monkeypatch.setattr("k3code.daemon.slash_via_daemon", fake_daemon)
    out = await jobs(server, "bg")
    assert "turn is still running" in out and called == [] and sid in server.live
    server.session.turn_task.cancel()
    await m.close()


async def test_a_daemon_that_refuses_gives_the_session_back(tmp_path, monkeypatch):
    server, m, _ = await tui(tmp_path, monkeypatch)
    daemon_is(monkeypatch, True)
    sid = server.session.session_id

    async def broken(command, **kw):
        raise ConnectionError("gone")

    monkeypatch.setattr("k3code.daemon.slash_via_daemon", broken)
    out = await jobs(server, "bg")
    assert "did not take the session" in out and sid in server.live
    await m.close()


async def test_bg_with_a_ref_is_forwarded_so_the_daemon_resumes_it(tmp_path, monkeypatch):
    server, m, _ = await tui(tmp_path, monkeypatch)
    daemon_is(monkeypatch, True)
    sid = server.session.session_id
    seen = []

    async def fake_daemon(command, **kw):
        seen.append(command)
        return "Job night (1) is active in the daemon."

    monkeypatch.setattr("k3code.daemon.slash_via_daemon", fake_daemon)
    assert "active in the daemon" in await jobs(server, "bg night")
    assert seen == ["jobs bg night"] and sid in server.live  # this session is not touched
    await m.close()


# ── the daemon's side ──


async def test_adopt_makes_a_job_of_a_stored_session_with_the_default_prompt(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    stored = server.store.create(model="m-x", provider="", cwd=str(tmp_path))
    stored.messages.append({"role": "user", "content": "earlier work"})
    server.store.save(stored)
    out = await jobs(server, f"adopt {stored.session_id} --name night --interval 5m --forever")
    row = m.get("night")
    assert "runs in the daemon" in out and "--forever" in out
    assert row["session_id"] == stored.session_id and row["prompt"] == ADOPT_PROMPT and row["interval"] == "5m"
    assert row["model"] == "m-x" and row["cwd"] == str(tmp_path)
    again = server.store.get(stored.session_id)
    assert again.meta["origin"] == "job" and [x["content"] for x in again.messages] == ["earlier work"]
    assert server.live[stored.session_id].stored.messages  # loaded through the daemon's resume path
    assert "unknown session" in await jobs(server, "adopt nope")
    await m.close()


async def test_adopt_is_refused_outside_the_daemon_and_with_a_running_turn(tmp_path, monkeypatch):
    server, m, _ = await tui(tmp_path, monkeypatch)
    assert "daemon only" in await jobs(server, "adopt x")
    server.socket_path = tmp_path / "gateway.sock"
    busy = server.session
    busy.turn_task = asyncio.get_running_loop().create_task(asyncio.Event().wait())
    assert "turn is running" in await jobs(server, f"adopt {busy.session_id}")
    assert m.list() == []
    busy.turn_task.cancel()
    await m.close()


async def test_bg_inside_the_daemon_adopts_the_current_session_and_moves_the_client(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    sid = server.session.session_id
    reply = await call(server, "slash.exec", {"command": "jobs bg --name here"})
    assert m.get("here")["session_id"] == sid and reply["new_session_id"] != sid
    assert server.store.get(sid).meta["origin"] == "job"
    await m.close()


async def test_bg_with_a_ref_in_the_daemon_starts_a_paused_job(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    await jobs(server, "create --name night work")
    m.pause("night")
    assert "is active in the daemon" in await jobs(server, "bg night")
    assert m.get("night")["state"] == "active"
    assert "No job matches" in await jobs(server, "bg zzz")
    await m.close()


async def test_bg_of_an_imported_job_refuses_until_resume_has_created_its_session(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    m.create(session_id="", name="old", prompt="keep going", interval="5m", imported_notes=["a note"])
    live_before = set(server.live)
    out = await jobs(server, "bg old")
    assert "has no session yet" in out and "/jobs resume" in out  # a clear refusal, not a crash
    row = m.get("old")
    assert row["state"] == "paused" and row["session_id"] == "" and set(server.live) == live_before
    assert "active" in await jobs(server, "resume old")  # resume creates the session, then starts the job
    row = m.get("old")
    assert row["state"] == "active" and row["session_id"] in server.live
    m.pause("old")
    assert "is active in the daemon" in await jobs(server, "bg old")  # now it has a session: bg works as usual
    assert m.get("old")["state"] == "active"
    await m.close()


# ── attach ──


async def test_attach_prints_the_command_and_opens_the_session_only_in_the_daemon(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    await jobs(server, "create --name night work")
    sid = m.get("night")["session_id"]
    reply = await call(server, "slash.exec", {"command": "jobs attach night"})
    assert f"k3code attach {sid}" in reply["output"] and "leaves it running" in reply["output"]
    assert reply["attach_session_id"] == sid
    server.socket_path = None  # the TUI's own process: resuming here would make a second writer
    plain = await call(server, "slash.exec", {"command": "jobs attach night"})
    assert f"k3code attach {sid}" in plain["output"] and "attach_session_id" not in plain
    assert "needs a job" in await jobs(server, "attach")
    assert m.get("night")["state"] == "active"  # attaching never stops the job
    await m.close()


async def test_a_prompt_typed_while_a_tick_runs_queues_behind_it(tmp_path, monkeypatch):
    server, m, _ = await gateway(tmp_path, monkeypatch, daemon=True)
    live = server.session
    started, release, ran = asyncio.Event(), asyncio.Event(), []

    async def fake_turn(session, prompt, drain=True):
        ran.append(str(prompt))
        if len(ran) == 1:
            started.set()
            await release.wait()
        return "done", "ok"

    monkeypatch.setattr(server, "_run_turn", fake_turn)
    tick = asyncio.create_task(ServerRunner(server).run_prompt("tick 1", session_id=live.session_id))
    await started.wait()
    queued = await call(server, "prompt.submit", {"text": "from the attached user", "session_id": live.session_id})
    assert queued["status"] == "queued" and live.pending_prompts == ["from the attached user"]
    assert ran == ["tick 1"]  # not run alongside the tick
    release.set()
    await tick
    await live.turn_task
    assert ran == ["tick 1", "from the attached user"] and live.pending_prompts == []
    await m.close()
