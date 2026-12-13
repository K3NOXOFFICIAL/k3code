"""The permissions hub's gateway side: recent asks, permissions.snapshot/set/remove and the mcp.* RPCs."""

from __future__ import annotations

from types import SimpleNamespace

from k3code.gateway.asks import AskRing


def test_recent_asks_is_the_ring_newest_first_and_capped():
    from k3code.gateway.server import recent_asks

    ring = AskRing()
    for tool in ("bash", "write", "edit"):
        ring.add(tool, {})
    session = SimpleNamespace(asks=ring)
    assert [r["tool"] for r in recent_asks(session)] == ["edit", "write", "bash"]
    assert [r["tool"] for r in recent_asks(session, limit=2)] == ["edit", "write"]


async def _error(server, method: str, params: dict) -> dict:
    """The error of a call that must fail with invalid params (-32602)."""
    import json

    n = len(server._frames)
    await server._handle_line(json.dumps({"jsonrpc": "2.0", "id": 9, "method": method, "params": params}))
    (frame,) = [json.loads(x) for x in server._frames[n:] if json.loads(x).get("id") == 9]
    assert frame["error"]["code"] == -32602
    return frame["error"]


def _rows(snap: dict, source: str) -> list[tuple[str, str, str]]:
    return [(r["action"], r["tool"], r["pattern"]) for r in snap["rules"] if r["source"] == source]


async def test_snapshot_has_rules_recent_denied_ask_redacted_and_mcp(tmp_path, monkeypatch):
    import json

    from test_asks_gateway import FAKE_TOKEN
    from test_permissions_gateway import bash, call, make_server, run_turn

    cmd = f'curl -H "Authorization: Bearer {FAKE_TOKEN}" https://example.invalid'
    server, _ = make_server(tmp_path, [bash(cmd), "ok"], monkeypatch)
    await call(server, "session.create", {"cwd": str(tmp_path)})
    await run_turn(server, "go", [{"choice": "deny", "reason": "no"}])
    snap = await call(server, "permissions.snapshot", {})
    assert snap["mode"] == "default" and "plan" in snap["modes"]
    builtin = [r for r in snap["rules"] if r["source"] == "builtin"]
    assert builtin and all(r["scope"] is None and r["editable"] is False for r in builtin)
    assert set(snap["rules"][0]) == {"id", "source", "scope", "action", "tool", "pattern", "editable"}
    (rec,) = snap["recent"]
    assert (rec["tool"], rec["status"], rec["reason"]) == ("bash", "denied", "no")
    assert FAKE_TOKEN not in json.dumps(snap)
    assert snap["mcp"] == []


async def test_snapshot_without_session_has_no_recent(tmp_path, monkeypatch):
    from test_permissions_gateway import call, make_server

    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    snap = await call(server, "permissions.snapshot", {})
    assert snap["recent"] == [] and snap["rules"]


async def test_set_round_trips_each_scope_and_replace_and_remove(tmp_path, monkeypatch):
    from test_permissions_gateway import call, make_server

    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    await call(server, "session.create", {"cwd": str(tmp_path)})
    for scope, action in (("session", "allow"), ("project", "deny"), ("user", "ask")):
        res = await call(
            server, "permissions.set", {"action": action, "tool": "bash", "pattern": f"{scope} *", "scope": scope}
        )
        assert res["ok"] and res["rule"]["scope"] == scope
        assert (action, "bash", f"{scope} *") in _rows(res["snapshot"], scope)
        row = next(r for r in res["snapshot"]["rules"] if r["pattern"] == f"{scope} *")
        assert (row["scope"], row["editable"]) == (scope, True)
    snap = await call(server, "permissions.snapshot", {})
    assert ("deny", "bash", "project *") in _rows(snap, "project")
    assert ("ask", "bash", "user *") in _rows(snap, "user")

    pid = next(r["id"] for r in snap["rules"] if r["pattern"] == "project *")
    res = await call(
        server,
        "permissions.set",
        {"action": "allow", "tool": "bash", "pattern": "edited *", "scope": "project", "replace_id": pid},
    )
    assert _rows(res["snapshot"], "project") == [("allow", "bash", "edited *")]

    sid = next(r["id"] for r in res["snapshot"]["rules"] if r["pattern"] == "session *")
    res = await call(server, "permissions.remove", {"id": sid})
    assert res["ok"] and _rows(res["snapshot"], "session") == []
    assert (await call(server, "permissions.remove", {"id": "u99"}))["ok"] is False


async def test_set_and_remove_reject_builtin_bad_params_and_sessionless_session_scope(tmp_path, monkeypatch):
    from test_permissions_gateway import call, make_server

    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    err = await _error(
        server, "permissions.set", {"action": "allow", "tool": "bash", "pattern": "x", "scope": "session"}
    )
    assert "session" in err["message"]
    assert "session" in (await _error(server, "permissions.remove", {"id": "s1"}))["message"]
    # without a session the project scope still works (a fresh state of the project dir)
    res = await call(server, "permissions.set", {"action": "deny", "tool": "bash", "pattern": "x", "scope": "user"})
    assert ("deny", "bash", "x") in _rows(res["snapshot"], "user")

    await call(server, "session.create", {"cwd": str(tmp_path)})
    bid = next(r["id"] for r in (await call(server, "permissions.snapshot", {}))["rules"] if r["source"] == "builtin")
    assert "Built-in" in (await _error(server, "permissions.remove", {"id": bid}))["message"]
    bad = {"action": "allow", "tool": "bash", "pattern": "x", "scope": "user", "replace_id": bid}
    assert "Built-in" in (await _error(server, "permissions.set", bad))["message"]
    await _error(server, "permissions.set", {"action": "maybe", "tool": "bash", "pattern": "x", "scope": "user"})
    await _error(server, "permissions.set", {"action": "allow", "tool": "bash", "pattern": "x", "scope": "galaxy"})
    await _error(server, "permissions.set", {"action": "allow", "pattern": "x", "scope": "user"})


def _mcp_project(tmp_path, monkeypatch):
    """A server with a (disabled) config MCP server and a trusted project whose .mcp.json declares ``fake``."""
    import json
    import sys
    from pathlib import Path

    from k3code import trust
    from test_permissions_gateway import make_server

    cfg = {"servers": {"cfgsrv": {"command": "unused", "enabled": False}}}
    server, _ = make_server(tmp_path, ["ok"], monkeypatch, mcp=cfg)
    fake = str(Path(__file__).parent / "fake_mcp_server.py")
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"fake": {"command": sys.executable, "args": [fake]}}}), encoding="utf-8"
    )
    trust.record(tmp_path, trusted=True)
    return server


def _mcp_row(rows: list[dict], name: str) -> dict:
    (row,) = [r for r in rows if r["name"] == name]
    return row


async def test_snapshot_lists_config_and_mcp_json_servers(tmp_path, monkeypatch):
    from test_permissions_gateway import call

    server = _mcp_project(tmp_path, monkeypatch)
    await call(server, "session.create", {"cwd": str(tmp_path)})
    rows = (await call(server, "permissions.snapshot", {}))["mcp"]
    assert _mcp_row(rows, "cfgsrv")["source"] == "config" and _mcp_row(rows, "cfgsrv")["enabled"] is False
    fake = _mcp_row(rows, "fake")
    assert fake == {"name": "fake", "source": ".mcp.json", "enabled": False, "status": "available", "tools": 0}
    assert (await call(server, "mcp.list", {}))["servers"] == rows


async def test_mcp_set_toggles_a_mcp_json_server_and_rejects_config_and_unknown(tmp_path, monkeypatch):
    from k3code import mcpjson
    from test_permissions_gateway import call

    server = _mcp_project(tmp_path, monkeypatch)
    sid = (await call(server, "session.create", {"cwd": str(tmp_path)}))["session_id"]
    res = await call(server, "mcp.set", {"name": "fake", "enabled": True, "session_id": sid})
    assert res["ok"] is True and list(mcpjson.split(tmp_path)[0]) == ["fake"]
    fake = _mcp_row(res["servers"], "fake")
    assert fake["enabled"] is True and fake["status"] == "pending"  # enabled, not started (no ensure_started)
    assert "fake" in server.mcp.servers and server.mcp.states() == []

    res = await call(server, "mcp.set", {"name": "fake", "enabled": False, "session_id": sid})
    assert mcpjson.split(tmp_path) == ({}, ["fake"]) and "fake" not in server.mcp.servers
    assert _mcp_row(res["servers"], "fake")["status"] == "available"

    err = await _error(server, "mcp.set", {"name": "cfgsrv", "enabled": True, "session_id": sid})
    assert "config" in err["message"]
    assert "nope" in (await _error(server, "mcp.set", {"name": "nope", "enabled": True, "session_id": sid}))["message"]
    await _error(server, "mcp.set", {"name": "fake", "enabled": "yes", "session_id": sid})


async def test_mcp_reload_restarts_the_enabled_servers(tmp_path, monkeypatch):
    from test_permissions_gateway import call

    server = _mcp_project(tmp_path, monkeypatch)
    sid = (await call(server, "session.create", {"cwd": str(tmp_path)}))["session_id"]
    try:
        await call(server, "mcp.set", {"name": "fake", "enabled": True, "session_id": sid})
        res = await call(server, "mcp.reload", {"session_id": sid})
        assert res["ok"] is True
        fake = _mcp_row(res["servers"], "fake")
        assert fake["status"] == "connected" and fake["tools"] == 4
        assert _mcp_row(res["servers"], "cfgsrv")["enabled"] is False
    finally:
        await server.close()


async def _denied_bash(tmp_path, monkeypatch, cmd: str):
    """A server whose live session denied ``cmd``; (server, provider, rid of the denied ask)."""
    from test_permissions_gateway import bash, call, make_server, run_turn

    server, provider = make_server(tmp_path, [bash(cmd), "ok"], monkeypatch)
    await call(server, "session.create", {"cwd": str(tmp_path)})
    await run_turn(server, "go", [{"choice": "deny", "reason": "no"}])
    (rec,) = server.session.asks.recent(1)
    assert rec["status"] == "denied"
    return server, provider, rec["rid"]


async def test_retry_of_a_side_effecting_call_needs_confirm_and_shows_a_redacted_preview(tmp_path, monkeypatch):
    import json

    from test_asks_gateway import FAKE_TOKEN
    from test_permissions_gateway import call

    cmd = f'curl -H "Authorization: Bearer {FAKE_TOKEN}" https://example.invalid'
    server, provider, rid = await _denied_bash(tmp_path, monkeypatch, cmd)
    task, calls = server.session.turn_task, provider.n
    res = await call(server, "permissions.retry", {"rid": rid, "scope": "project"})
    assert res["needs_confirm"] is True and "queued" not in res
    assert res["preview"]["tool"] == "bash" and set(res["preview"]) == {"tool", "command", "pattern", "arguments"}
    assert FAKE_TOKEN not in json.dumps(res)
    assert server.session.turn_task is task and provider.n == calls and server.session.pending_prompts == []
    assert not (tmp_path / ".k3code" / "config.yaml").exists()


async def test_confirmed_retry_stores_the_rule_and_queues_an_automated_turn(tmp_path, monkeypatch):
    from test_permissions_gateway import call

    server, provider, rid = await _denied_bash(tmp_path, monkeypatch, "git commit -m x")
    res = await call(server, "permissions.retry", {"rid": rid, "scope": "project", "confirm": True})
    assert res["queued"] is True and res["scope"] == "project" and res["rule"]["pattern"] == "git commit *"
    assert "git commit *" in (tmp_path / ".k3code" / "config.yaml").read_text()
    await server.session.turn_task
    last_user = [m for m in provider.seen[-1] if m.role == "user"][-1]
    assert "Permission is now granted for bash git commit *" in str(last_user.content)


async def test_retry_of_a_read_only_call_queues_without_confirm_and_unknown_rid_is_invalid(tmp_path, monkeypatch):
    from test_permissions_gateway import call, make_server

    server, provider = make_server(tmp_path, ["ok"], monkeypatch)
    await call(server, "session.create", {"cwd": str(tmp_path)})
    rid = server.session.asks.add("read", {"path": "/etc/x"}, pattern="/etc/*").rid
    res = await call(server, "permissions.retry", {"rid": rid})
    assert res == {"queued": True}
    await server.session.turn_task
    assert "read /etc/*" in str([m for m in provider.seen[-1] if m.role == "user"][-1].content)
    assert "unknown ask" in (await _error(server, "permissions.retry", {"rid": "ask-999"}))["message"]


async def test_retry_while_a_turn_runs_is_queued_behind_it(tmp_path, monkeypatch):
    from test_permissions_gateway import call, make_server

    server, _ = make_server(tmp_path, [], monkeypatch)
    await call(server, "session.create", {"cwd": str(tmp_path)})
    live = server.session
    rid = live.asks.add("bash", {"command": "make"}, pattern="make *").rid
    live.streaming = True  # a turn owns the session
    res = await call(server, "permissions.retry", {"rid": rid, "confirm": True})
    assert res == {"queued": True}
    assert live.pending_prompts == ["Permission is now granted for bash make *; retry the previous request."]
    assert live.turn_task is None
