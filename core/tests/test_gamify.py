"""Gamification core: engine rules, the 0600 store, level gating, /vibe, the gateway RPC and its event."""

from __future__ import annotations

import os
import stat
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from k3code.commands.builtin import build_registry
from k3code.config import Settings
from k3code.gamify import Gamify, GamifyStore, engine
from k3code.providers.types import Message, StreamEvent, ToolCall
from test_gateway import make_server, rpc

DAY = 86400.0
T0 = datetime(2026, 3, 2, 10, 0).timestamp()


def run(state, kind, at=T0, **data):
    return engine.apply(state, kind, at, **data)


def kinds(awards):
    return [a.achievement or a.kind for a in awards]


def test_first_commit_and_input_state_is_not_mutated():
    s0 = engine.new_state()
    s1, awards = run(s0, "tool", ok=True, commit=True)
    assert "first_commit" in kinds(awards) and "first_commit" in s1["achievements"]
    assert s0 == engine.new_state()


def test_green_then_bug_squashed_needs_a_red_run_first():
    s, a = run(engine.new_state(), "tool", ok=True, test="pass", session="a")
    assert "first_green" in kinds(a) and "bug_squashed" not in kinds(a)
    s, _ = run(s, "tool", ok=True, test="fail", session="a")
    s, a = run(s, "tool", ok=True, test="pass", session="a")
    assert "bug_squashed" in kinds(a)
    _, a = run(s, "tool", ok=True, test="pass", session="a")
    assert "bug_squashed" not in kinds(a)


def test_ten_clean_tools_and_a_failure_restarts_quietly():
    s = engine.new_state()
    for _ in range(9):
        s, _ = run(s, "tool", ok=True)
    s, a = run(s, "tool", ok=False)
    assert a == [] and s["clean_run"] == 0
    for _ in range(9):
        s, a = run(s, "tool", ok=True)
        assert "clean_ten" not in kinds(a)
    s, a = run(s, "tool", ok=True)
    assert "clean_ten" in kinds(a)


def test_goal_done_and_job_24h():
    s, a = run(engine.new_state(), "goal_done")
    assert "goal_done" in kinds(a)
    s, _ = run(engine.new_state(), "job_tick", job_id="j", ok=True)
    s, a = run(s, "job_tick", at=T0 + DAY - 1, job_id="j", ok=True)
    assert "job_24h" not in kinds(a)
    _, a = run(s, "job_tick", at=T0 + DAY, job_id="j", ok=True)
    assert "job_24h" in kinds(a)


def test_streak_pauses_and_never_resets():
    s, _ = run(engine.new_state(), "tool", ok=True)
    s, _ = run(s, "tool", at=T0 + DAY, ok=True)
    assert s["streak"]["days"] == 2
    view = engine.summary(s, T0 + 10 * DAY)
    assert view["streak"]["paused"] and view["streak"]["days"] == 2
    s, a = run(s, "tool", at=T0 + 10 * DAY, ok=True)
    assert s["streak"]["days"] == 3 and any(x.kind == "streak" and "nothing was lost" in x.message for x in a)
    assert "streak_3" in s["achievements"]
    assert not any(w in x.message.lower() for x in a for w in ("lost your", "broke", "missed"))


def test_xp_levels_and_micro_goals():
    assert [engine.level_for(x) for x in (0, 49, 50, 199, 200)] == [1, 1, 2, 2, 3]
    s, _ = run(engine.new_state(), "tool", ok=True)
    goals = s["micro"]["goals"]
    assert len(goals) == engine.MICRO_PER_DAY
    s["micro"]["goals"] = [{"id": "five_tools", "progress": 4, "target": 5, "done": False}]
    s, a = run(s, "tool", ok=True)
    assert "micro_goal" in kinds(a) and s["counters"]["quick_win"] == 1
    assert engine.summary(s, T0)["micro"][0]["done"]


def test_focus_checkin_then_block_done():
    s = engine.focus_start(engine.new_state(), T0, 25)
    s, a = run(s, "tick", at=T0 + 5 * 60)
    assert a == []
    s, a = run(s, "tick", at=T0 + 10 * 60)
    assert kinds(a) == ["checkin"] and "10 min" in a[0].message
    s, a = run(s, "tick", at=T0 + 26 * 60)
    assert "focus_done" in kinds(a) and s["focus"] is None
    assert "first_focus" in s["achievements"]


def test_classify_tool_reads_commits_and_test_runs():
    bash = lambda cmd, out: engine.classify_tool("bash", {"command": cmd}, out)  # noqa: E731
    assert bash('git commit -m "x"', "[main abc] x")["commit"]
    assert not bash("git commit -m x", "boom\n[exit code 1]")["commit"]
    assert not bash("echo git commit", "git commit")["commit"]
    assert bash("git -C /p commit -m x", "[main abc] x")["commit"]
    assert bash("git -c a=b commit", "[main abc] x")["commit"]
    import threading

    res: list[object] = []
    t = threading.Thread(target=lambda: res.append(bash("git " + "-a " * 60 + "x", "ok")["commit"]), daemon=True)
    t.start()
    t.join(2)
    assert not t.is_alive() and res == [False]
    assert bash("pytest -q", "3 passed")["test"] == "pass"
    assert bash("pytest -q", "1 failed\n[exit code 1]")["test"] == "fail"
    assert bash("ls", "a")["test"] is None
    assert engine.classify_tool("read", {}, "Error: nope")["ok"] is False


def make_game(tmp_path, level="gentle", reduce_motion=False, now=T0):
    cfg = SimpleNamespace(level=level, reduce_motion=reduce_motion)
    sent: list = []
    clock = [now]
    game = Gamify(
        lambda: cfg,
        lambda p, s: sent.append((p, s)),
        store=GamifyStore(tmp_path / "gamify.json"),
        clock=lambda: clock[0],
    )
    return game, cfg, sent, clock


def test_store_is_0600_and_survives_garbage(tmp_path):
    game, _, _, _ = make_game(tmp_path)
    game.goal_done("s1")
    path = tmp_path / "gamify.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert not [p for p in tmp_path.iterdir() if ".tmp-" in p.name]
    path.write_text("{not json")
    assert game.snapshot()["xp"] == 0
    game.goal_done("s1")
    assert game.snapshot()["counters"]["goal"] == 1


def test_off_records_and_emits_nothing(tmp_path):
    game, _, sent, _ = make_game(tmp_path, "off")
    assert game.goal_done("s") == [] and game.on_tool_result("s", "1", "bash", "x") == [] and sent == []
    assert not (tmp_path / "gamify.json").exists()
    assert game.snapshot()["level"] == "off"


def test_gentle_vs_full_vs_reduce_motion_payloads(tmp_path):
    game, cfg, sent, _ = make_game(tmp_path)
    (p,) = [x for x in game.goal_done("s") if x["kind"] == "goal_done"]
    assert p["intensity"] == "gentle" and p["animation"] == "none" and p["sound"] is False
    assert sent[0][1] == "s"
    game.note_call("s", "t1", "bash", {"command": "pytest -q"})
    gentle_green = [x for x in game.on_tool_result("s", "t2", "bash", "ok") if x["kind"] == "green"]
    assert gentle_green == []  # gentle skips the small ones
    cfg.level = "full"
    game2, _, _, _ = make_game(tmp_path / "b", "full")
    (p,) = [x for x in game2.goal_done("s") if x["kind"] == "goal_done"]
    assert p["intensity"] == "full" and p["animation"] == "confetti" and p["sound"] is True
    game3, _, _, _ = make_game(tmp_path / "c", "full", reduce_motion=True)
    (p,) = [x for x in game3.goal_done("s") if x["kind"] == "goal_done"]
    assert p["animation"] == "none" and p["sound"] is False and p["reduce_motion"] is True
    assert set(p) == {
        "kind",
        "message",
        "achievement",
        "xp",
        "total_xp",
        "level_num",
        "intensity",
        "animation",
        "sound",
        "reduce_motion",
        "at",
    }


def test_tool_result_uses_the_remembered_call_arguments(tmp_path):
    game, _, sent, _ = make_game(tmp_path, "full")
    game.note_call("s", "t1", "bash", {"command": "git commit -m x"})
    out = game.on_tool_result("s", "t1", "bash", "[main 1] x")
    assert "first_commit" in [p["achievement"] for p in out]


def test_config_default_is_gentle_and_validates():
    assert Settings().gamify.level == "gentle" and Settings().gamify.reduce_motion is False
    with pytest.raises(ValueError):
        Settings(gamify={"level": "loud"})


async def test_vibe_command_levels_and_stats(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    reg = build_registry()
    cfg = Settings()
    ctx = SimpleNamespace(config=cfg)
    out = await reg.dispatch(ctx, "vibe", "off", None)
    assert cfg.gamify.level == "off" and "off" in out["message"]
    assert "gamify" in (tmp_path / "config.yaml").read_text()
    out = await reg.dispatch(ctx, "vibe", "on", None)
    assert cfg.gamify.level == "gentle"
    await reg.dispatch(ctx, "vibe", "level full", None)
    assert cfg.gamify.level == "full"
    assert "Unknown level" in (await reg.dispatch(ctx, "vibe", "level loud", None))["message"]
    assert cfg.gamify.level == "full"
    assert "Vibe: full" in (await reg.dispatch(ctx, "vibe", "stats", None))["message"]
    assert "First commit" in (await reg.dispatch(ctx, "vibe", "achievements", None))["message"]
    assert "Focus block started" in (await reg.dispatch(ctx, "vibe", "focus start 15", None))["message"]
    assert "Focus: 0/15" in (await reg.dispatch(ctx, "vibe", "stats", None))["message"]
    assert "stopped" in (await reg.dispatch(ctx, "vibe", "focus stop", None))["message"]
    assert "Usage" in (await reg.dispatch(ctx, "vibe", "bogus", None))["message"]


async def test_gateway_snapshot_rpc_and_wired_seams(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    server = make_server()
    res = (await rpc(server, "gamify.snapshot"))["result"]
    assert res["level"] == "gentle" and res["level_num"] == 1 and "achievements" in res
    assert "vibe" in server.commands.names()
    # a tool call announced and completed on a live session reaches gamify and comes back as a gamify.event frame
    sid = server.store.create(model="m", cwd=str(tmp_path)).session_id
    live = server.live_for(server.store.get(sid))
    call = ToolCall(id="t1", name="bash", arguments={"command": "git commit -m x"})
    server._announce_tool(live, call)
    server._on_stream_event(
        live,
        StreamEvent(type="done", message=Message(role="tool", content="[main 1] x", tool_call_id="t1", name="bash")),
    )
    events = [e for e in server.event_log if e["type"] == "gamify.event"]
    assert "first_commit" in [e["payload"]["achievement"] for e in events]
    assert {e["session"] for e in events} == {sid}
    assert (tmp_path / "gamify.json").exists()


def test_one_event_per_day_does_not_double_count(tmp_path):
    game, _, _, clock = make_game(tmp_path)
    game.goal_done("s")
    game.goal_done("s")
    clock[0] += timedelta(days=1).total_seconds()
    game.goal_done("s")
    assert game.snapshot()["streak"]["days"] == 2
