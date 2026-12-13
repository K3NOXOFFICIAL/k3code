"""A hung or flapping MCP server must never decide how long a turn waits, and must not be re-launched per turn.

The failure this covers (2026-12-13): the gateway awaited every server's startup before the turn's first
prompt, with no deadline, and ``close()`` threw the failure records away — so with a slow remote server in
``mcp.servers`` the first message of EVERY turn paid the full connect timeout, and a server that never
answered was torn down and relaunched each turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from pathlib import Path

from k3code import mcpclient
from k3code.mcpclient import RESTART_BACKOFF_MAX_S, RESTART_BACKOFF_S, McpManager, McpServerConfig, _backoff
from k3code.mcpjson import merged
from m1cmd_helpers import make_server

FAKE = Path(__file__).resolve().parent / "fake_mcp_server.py"


def _never_answers(name: str) -> McpServerConfig:
    """A server that connects and then never answers: `sleep 600` holds its stdin open."""
    return McpServerConfig(command="sleep", args=["600"])


def _dies(name: str) -> McpServerConfig:
    """A server that exits at once: every start fails."""
    return McpServerConfig(command="false")


# ---------------------------------------------------------------- the wait a turn pays


async def test_a_turn_pays_no_more_than_the_wait_it_asked_for():
    """Three servers that never answer: ensure_started(wait=0.2) returns in ~0.2 s, not 3x the connect timeout."""
    mgr = McpManager({f"s{i}": _never_answers(f"s{i}") for i in range(3)})
    start = time.monotonic()
    await mgr.ensure_started(wait=0.2)
    elapsed = time.monotonic() - start
    assert elapsed < 1.5, f"a turn waited {elapsed:.2f}s for servers that do not answer"
    await mgr.close()


async def test_a_server_that_answers_later_joins_without_being_restarted():
    """A slow server joins on a later turn; it is not torn down and relaunched."""
    # a real stdio server, whose startup a later turn must pick up without a relaunch
    mgr = McpManager({"late": McpServerConfig(command=sys.executable, args=[str(FAKE)])})
    await mgr.ensure_started(wait=0.001)  # far too little for the interpreter to boot
    assert "late" not in mgr.tools(), "a slow server must not hold up the turn"
    for _ in range(100):
        await asyncio.sleep(0.05)
        await mgr.ensure_started(wait=0.0)
        if {s.name for s in mgr.states() if s.status == "connected"} == {"late"}:
            break
    states = {s.name: s.status for s in mgr.states()}
    assert states.get("late") == "connected", states
    assert {t.qualified for t in mgr.tools()} >= {"mcp__late__echo", "mcp__late__add"}, mgr.tools()
    await mgr.close()


# ---------------------------------------------------------------- the restart back-off


async def test_a_failed_server_is_not_relaunched_on_every_turn(monkeypatch):
    """Six turns against a server that dies at once launch it once, not six times."""
    mgr = McpManager({"dead": _dies("dead")})
    launches: list[float] = []
    real = mgr._launch

    def _tracked(name: str, cfg: McpServerConfig, failures: int = 0) -> object:
        launches.append(time.monotonic())
        return real(name, cfg, failures)

    monkeypatch.setattr(mgr, "_launch", _tracked)
    for _ in range(6):  # six turns
        await mgr.ensure_started(wait=0.0)
    assert len(launches) == 1, f"a dead server was launched {len(launches)} times in 6 turns"
    await asyncio.sleep(0.05)  # let the runner record its failure
    await mgr.ensure_started(wait=0.0)
    assert len(launches) == 1, "the back-off did not hold: a failed server was relaunched at once"
    assert mgr.retry_in(mgr.states()[0]) is not None
    await mgr.close()


async def test_the_backoff_floors_at_30s_and_caps_at_10min():
    assert _backoff(1) == RESTART_BACKOFF_S == 30.0
    assert _backoff(2) == 60.0
    assert _backoff(10) == RESTART_BACKOFF_MAX_S == 600.0
    assert _backoff(500) == 600.0


async def test_a_failed_server_comes_back_once_its_backoff_is_over(monkeypatch):
    """The old behaviour broke a server that was down at boot for good; this one returns by itself."""
    clock = [1000.0]
    mgr = McpManager({"dead": _dies("dead")}, clock=lambda: clock[0])
    launches: list[str] = []
    real = mgr._launch

    def _tracked(name: str, cfg: McpServerConfig, failures: int = 0) -> object:
        launches.append(name)
        return real(name, cfg, failures)

    monkeypatch.setattr(mgr, "_launch", _tracked)
    await mgr.ensure_started(wait=2.0)  # `false` exits at once: the wait ends with its failure recorded
    clock[0] += 29.0  # still inside the 30 s floor
    await mgr.ensure_started(wait=2.0)
    assert len(launches) == 1, launches
    clock[0] += 2.0  # past it
    await mgr.ensure_started(wait=2.0)
    assert len(launches) == 2, f"a failed server was not relaunched after its back-off: {launches}"
    await mgr.close()


async def test_the_backoff_resets_once_the_server_connects():
    """Two failures in a row double the wait; a connect starts the count again, so the next failure waits 30 s."""
    clock = [1000.0]
    mgr = McpManager({"x": _dies("x")}, clock=lambda: clock[0])
    await mgr.ensure_started(wait=2.0)
    assert mgr.retry_in(mgr.states()[0]) == 30
    clock[0] += 31.0
    await mgr.ensure_started(wait=2.0)  # relaunched, fails again
    assert mgr.retry_in(mgr.states()[0]) == 60
    mgr._runners["x"].cfg = McpServerConfig(command=sys.executable, args=[str(FAKE)])  # the server is fixed
    clock[0] += 61.0
    await mgr.ensure_started()  # relaunched, connects
    assert mgr.states()[0].status == "connected", mgr.states()
    with contextlib.suppress(Exception):
        await mgr.call("mcp__x__die", {})  # the server crashes
    for _ in range(100):
        if mgr.states()[0].status == "failed":
            break
        await asyncio.sleep(0.05)
    assert mgr.retry_in(mgr.states()[0]) == 30, "a connect must reset the back-off to its 30 s floor"
    await mgr.close()


# ---------------------------------------------------------------- one notice per back-off period


async def test_a_dead_server_notices_at_most_once_per_backoff_period():
    """Six turns about the same dead server produce one notice, not six."""
    mgr = McpManager({"dead": _dies("dead")})
    notices: list[tuple[str, str]] = []
    for _ in range(6):  # six turns
        notices += await mgr.ensure_started(wait=2.0)
    assert [n for n, _ in notices] == ["dead"], notices
    assert "retry in 30 s" in notices[0][1]
    await mgr.close()


async def test_a_turn_shows_the_notice_of_a_dead_server_once(tmp_path, monkeypatch):
    """The gateway's own path: the notice reaches the user, once across several turns."""
    srv, provider = make_server(tmp_path, monkeypatch)
    srv.mcp.configure(merged({"dead": _dies("dead")}, tmp_path))
    provider.replies = ["one", "two", "three"]
    live = srv.live_for(srv.store.create(title="t", model="default", cwd=str(tmp_path)))
    for text in ("a", "b", "c"):
        await srv._run_turn(live, text)
    shown = [
        e["payload"]
        for e in srv.event_log
        if e["type"] == "notification.show" and str(e["payload"].get("key", "")).startswith("k3.mcp.")
    ]
    assert [p["key"] for p in shown] == ["k3.mcp.dead"], shown
    await srv.mcp.close()


# ---------------------------------------------------------------- a turn runs end to end with a dead server


async def test_a_turn_completes_with_a_server_that_never_answers(tmp_path, monkeypatch):
    """The gateway's own path: configure() must not launch anything, and the turn still finishes."""
    srv, provider = make_server(tmp_path, monkeypatch)
    cfg = merged({"slow": _never_answers("slow")}, tmp_path)
    srv.mcp.configure(cfg)
    assert srv.mcp.states() == [], "configure() must not launch anything: that is what made the first turn slow"
    provider.replies = ["all good"]
    srv.config.mcp.turn_wait_s = 0.3
    monkeypatch.setattr(mcpclient, "CONNECT_TIMEOUT", 10.0)  # without the turn's own wait it would pay this
    live = srv.live_for(srv.store.create(title="t", model="default", cwd=str(tmp_path)))
    start = time.monotonic()
    await srv._run_turn(live, "hi")
    elapsed = time.monotonic() - start
    assert provider.seen and provider.seen[-1], "the turn never reached the provider"
    assert elapsed < 3.0, f"the turn waited {elapsed:.2f}s for a server that never answers"
    await srv.mcp.close()


# ---------------------------------------------------------------- a server that joins during a turn


async def test_a_server_that_joins_mid_turn_is_not_offered_until_the_next_turn():
    """The turn's registry was built before the late server connected: the search must not call its tools callable."""
    from types import SimpleNamespace

    from k3code.extratools import register_mcp_tools
    from k3code.mcpclient import McpToolInfo
    from k3code.tools import build_registry

    connected = [McpToolInfo("early", "echo", "echo text", {"type": "object", "properties": {}})]
    mcp = SimpleNamespace(
        tools=lambda: list(connected),
        states=lambda: [],
        search=lambda q, limit=8: McpManager.search(SimpleNamespace(tools=lambda: list(connected)), q, limit),
        call=None,
    )
    reg = build_registry()
    register_mcp_tools(reg, mcp)  # the turn starts with the early server only
    connected.append(McpToolInfo("late", "echo", "echo text", {"type": "object", "properties": {}}))

    _, search = reg.get("mcp_tool_search")
    res = await search({"query": "mcp__late__echo"})
    assert "can now be called" not in res["content"], res
    assert "late" in res["content"] and "next turn" in res["content"], res
    assert "mcp__late__echo" not in {s.name for s in reg.specs()}
    res = await search({"query": "mcp__early__echo"})
    assert "can now be called" in res["content"] and "mcp__late__echo" not in res["content"], res
    assert "mcp__early__echo" in {s.name for s in reg.specs()}
