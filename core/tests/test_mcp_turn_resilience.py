"""A hung or flapping MCP server must never decide how long a turn waits, and must not be re-launched per turn.

The failure this covers (2026-12-13): the gateway awaited every server's startup before the turn's first
prompt, with no deadline, and ``close()`` threw the failure records away — so with a slow remote server in
``mcp.servers`` the first message of EVERY turn paid the full connect timeout, and a server that never
answered was torn down and relaunched each turn.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from k3code.mcpclient import RESTART_BACKOFF_MAX_S, RESTART_BACKOFF_S, McpManager, McpServerConfig, _backoff
from k3code.mcpjson import merged
from m1cmd_helpers import make_server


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
    fake = Path(__file__).resolve().parent / "fake_mcp_server.py"
    mgr = McpManager({"late": McpServerConfig(command=sys.executable, args=[str(fake)])})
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


async def test_a_failed_server_comes_back_once_its_backoff_is_over():
    """The old behaviour broke a server that was down at boot for good; this one returns by itself."""
    clock = [1000.0]
    mgr = McpManager({"dead": _dies("dead")}, clock=lambda: clock[0])
    await mgr.ensure_started(wait=0.0)
    await asyncio.sleep(0.05)
    clock[0] += 31.0  # past the 30 s floor
    await mgr.ensure_started(wait=0.0)
    assert {s.name for s in mgr.states()} == {"dead"}  # relaunched, still running its back-off count
    await mgr.close()


# ---------------------------------------------------------------- one notice per back-off period


async def test_a_dead_server_notices_at_most_once_per_backoff_period():
    """Six turns about the same dead server produce one notice, not six."""
    mgr = McpManager({"dead": _dies("dead")})
    await mgr.ensure_started(wait=0.0)
    await asyncio.sleep(0.05)  # `false` exits: the runner records the failure and queues one notice
    assert "dead" in {s.name for s in mgr.states() if s.status == "failed"}

    shown: list[tuple[str, dict]] = []
    session = SimpleNamespace(session_id="s", emit=lambda method, params: shown.append((method, params)))
    for _ in range(6):
        await mgr.notice_for_turn(session)
    assert len(shown) == 1, shown
    assert shown[0][1]["key"] == "k3.mcp.dead"
    await mgr.close()


# ---------------------------------------------------------------- a turn runs end to end with a dead server


async def test_a_turn_completes_with_a_server_that_never_answers(tmp_path, monkeypatch):
    """The gateway's own path: configure() must not launch anything, and the turn still finishes."""
    srv, provider = make_server(tmp_path, monkeypatch)
    cfg = merged({"slow": _never_answers("slow")}, tmp_path)
    srv.mcp.configure(cfg)
    assert srv.mcp.states() == [], "configure() must not launch anything: that is what made the first turn slow"
    provider.replies = ["all good"]
    live = srv.live_for(srv.store.create(title="t", model="default", cwd=str(tmp_path)))
    await srv._run_turn(live, "hi")
    assert provider.seen and provider.seen[-1], "the turn never reached the provider"
    await srv.mcp.close()
