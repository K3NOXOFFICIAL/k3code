"""The gateway starts MCP servers when it starts serving, not only when the first prompt arrives, and keeps the
warm-up's notices for that prompt (there was no turn yet to show them in)."""

from __future__ import annotations

import asyncio

from test_model_aliases import server  # noqa: F401 - the fixture


async def test_serve_starts_the_mcp_warm_task(server, tmp_path, monkeypatch):  # noqa: F811
    ran = asyncio.Event()

    async def warm():
        ran.set()

    monkeypatch.setattr(server, "_warm_mcp", warm)
    task = asyncio.create_task(server.serve(stdio=False, socket_path=tmp_path / "gw.sock"))
    await asyncio.wait_for(ran.wait(), 5)
    server.request_stop()
    await asyncio.wait_for(task, 5)


async def test_warm_up_notices_reach_the_first_turn(server, monkeypatch):  # noqa: F811
    calls: list[float | None] = []

    async def ensure(wait=None):
        calls.append(wait)
        return [("s", "mcp: s not ready, continuing without it")] if wait == 0 else []

    monkeypatch.setattr(server.mcp, "ensure_started", ensure)
    await server._warm_mcp()
    assert calls == [0]
    assert await server._mcp_start(2.0) == [("s", "mcp: s not ready, continuing without it")]
    assert server._mcp_notices == []
    assert calls == [0, 2.0]
