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
