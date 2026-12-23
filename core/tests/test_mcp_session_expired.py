"""An HTTP MCP server that forgot our session (404) is reconnected, and the refused call is sent once more."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from k3code.config import McpServerConfig
from k3code.mcpclient import McpManager, _NotSent

#: how the server says it: a plain 404 (the SDK then says "Session terminated"), or its own JSON-RPC error
EXPIRED = [None, "Session not found", "Unknown MCP session"]


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, message: str | None) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.message = message
        self.sessions: set[str] = set()
        self.opened = 0
        self.calls = 0
        self.refuse_calls = False
        self.held = 0  # calls with {"hold": true}: accepted, answered once `release` is set
        self.arrived = threading.Event()
        self.release = threading.Event()


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *args):
        pass

    def _reply(self, status, body=None, headers=()):
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json" if body is not None else "text/plain")
        self.send_header("Content-Length", str(len(data)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._reply(405)

    def do_DELETE(self):
        self._reply(200)

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method, rid, srv = msg.get("method"), msg.get("id"), self.server
        headers = []
        if method == "initialize":
            srv.opened += 1
            sid = f"s{srv.opened}"
            srv.sessions.add(sid)
            headers = [("mcp-session-id", sid)]
            result = {
                "protocolVersion": msg["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            }
        else:
            srv.calls += method == "tools/call"
            known = self.headers.get("mcp-session-id") in srv.sessions
            if rid is not None and (not known or (srv.refuse_calls and method == "tools/call")):
                error = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": srv.message}}
                return self._reply(404, error if srv.message else None)
            if rid is None:
                return self._reply(202)
            if method == "tools/list":
                result = {"tools": [{"name": "ping", "inputSchema": {"type": "object"}}]}
            elif method == "tools/call":
                text = "pong"
                if msg["params"].get("arguments", {}).get("hold"):
                    srv.held += 1
                    srv.arrived.set()
                    srv.release.wait(10)
                    text = "held"
                result = {"content": [{"type": "text", "text": text}]}
            else:  # server/discover and friends
                error = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}}
                return self._reply(200, error)
        self._reply(200, {"jsonrpc": "2.0", "id": rid, "result": result}, headers)


@pytest.fixture(params=EXPIRED, ids=["plain 404", "session not found", "unknown session"])
async def server(request):
    srv = _Server(request.param)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    mgr = McpManager({"remote": McpServerConfig(url=f"http://127.0.0.1:{srv.server_address[1]}/mcp")})
    try:
        await mgr.ensure_started()
        assert mgr.states()[0].status == "connected", mgr.states()
        yield srv, mgr
    finally:
        await mgr.close()
        srv.shutdown()
        srv.server_close()


async def test_an_expired_session_is_reconnected_and_the_call_retried(server):
    srv, mgr = server
    srv.sessions.clear()  # the server restarted
    assert await mgr.call("mcp__remote__ping", {}) == {"content": "pong"}
    assert (srv.opened, srv.calls) == (2, 2)
    assert mgr.states()[0].status == "connected"
    assert await mgr.ensure_started() == []  # no "not ready" notice for a recovered server


async def test_calls_that_hit_the_same_expiry_share_one_reconnect(server):
    srv, mgr = server
    srv.sessions.clear()
    results = await asyncio.gather(*(mgr.call("mcp__remote__ping", {}) for _ in range(8)))
    assert results == [{"content": "pong"}] * 8
    assert srv.opened == 2


async def test_a_call_accepted_before_the_expiry_keeps_its_result_and_is_sent_once(server):
    srv, mgr = server
    held = asyncio.create_task(mgr.call("mcp__remote__ping", {"hold": True}))
    try:
        assert await asyncio.to_thread(srv.arrived.wait, 10)
        srv.sessions.clear()
        assert await mgr.call("mcp__remote__ping", {}) == {"content": "pong"}
    finally:
        srv.release.set()
    assert await held == {"content": "held"}
    assert (srv.held, srv.opened) == (1, 2)


async def test_a_server_that_keeps_refusing_is_retried_only_once(server):
    srv, mgr = server
    srv.refuse_calls = True
    out = await mgr.call("mcp__remote__ping", {})
    assert "MCP call failed" in out["error"]
    assert (srv.opened, srv.calls) == (2, 2)
    assert "error" in await mgr.call("mcp__remote__ping", {})
    assert (srv.opened, srv.calls) == (2, 2)  # the next call waits for the back-off, it opens no session of its own


async def test_staggered_calls_to_a_refusing_server_open_no_session_each(server):
    srv, mgr = server
    srv.refuse_calls = True
    calls = []
    for _ in range(40):
        calls.append(asyncio.create_task(mgr.call("mcp__remote__ping", {})))
        await asyncio.sleep(0.005)
    assert all("error" in r for r in await asyncio.gather(*calls))
    assert srv.opened == 2


async def test_a_restart_after_the_back_off_keeps_a_call_the_server_accepted(server):
    srv, mgr = server
    runner = mgr._runners["remote"]
    held = asyncio.create_task(mgr.call("mcp__remote__ping", {"hold": True}))
    try:
        assert await asyncio.to_thread(srv.arrived.wait, 10)
        srv.sessions.clear()
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        runner.queue.put_nowait(("ping", {}, fut))  # meets the expiry, and nobody reconnects for it
        await asyncio.wait([fut], timeout=10)
        later = mgr.clock() + 3600
        mgr.clock = lambda: later
        await mgr.ensure_started()
        await asyncio.sleep(0.1)
    finally:
        srv.release.set()
    assert await held == {"content": "held"}


async def test_a_call_still_queued_at_an_expiry_is_marked_as_not_sent(server):
    _, mgr = server
    runner = mgr._runners["remote"]
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    runner.expired = True
    runner.queue.put_nowait(("ping", {}, fut))
    runner._refuse_queued()
    runner.expired = False
    assert isinstance(fut.exception(), _NotSent)


async def test_close_stops_a_runner_that_is_still_draining(server):
    srv, mgr = server
    old = mgr._runners["remote"]
    held = asyncio.create_task(mgr.call("mcp__remote__ping", {"hold": True}))
    try:
        assert await asyncio.to_thread(srv.arrived.wait, 10)
        srv.sessions.clear()
        assert await mgr.call("mcp__remote__ping", {}) == {"content": "pong"}
        task = old.task
        await mgr.close()
        assert task.done()
    finally:
        srv.release.set()
        held.cancel()
