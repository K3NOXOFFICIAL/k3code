"""url: MCP servers go through the installed mcp's streamable-HTTP transport, whatever tuple shape it yields."""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path

import pytest
from mcp.client import streamable_http

from k3code.config import McpServerConfig
from k3code.mcpclient import McpManager

FAKE_SERVER = str(Path(__file__).parent / "fake_mcp_server.py")


@pytest.mark.parametrize("extra", [(), (lambda: None,)], ids=["2-tuple (mcp 2.x)", "3-tuple (mcp 1.x)"])
async def test_url_server_connects_whatever_stream_tuple_the_transport_yields(extra, monkeypatch):
    from mcp import StdioServerParameters
    from mcp.client.stdio import stdio_client

    clients: list[object] = []

    @contextlib.asynccontextmanager
    async def fake_transport(url, *, http_client):
        """Stands in for the network: the streams come from the repo's fake stdio MCP server."""
        clients.append(http_client)
        async with stdio_client(StdioServerParameters(command=sys.executable, args=[FAKE_SERVER])) as (read, write):
            yield (read, write, *extra)

    monkeypatch.setattr(streamable_http, "streamable_http_client", fake_transport)
    mgr = McpManager({"remote": McpServerConfig(url="http://127.0.0.1:9/mcp")})
    try:
        await mgr.ensure_started()
        (state,) = mgr.states()
    finally:
        await mgr.close()
    assert state.status == "connected", state.error
    assert len(state.tools) == 4
    assert len(clients) == 1
