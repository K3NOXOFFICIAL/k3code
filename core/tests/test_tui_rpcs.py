"""RPCs the Ink TUI calls directly. Each used to answer "Method not found", which the TUI shows as "the terminal UI
and the k3code backend are out of sync": `!cmd`, /undo, /retry, /usage, /status, /save, /reload, /reload-mcp,
/reload-skills, pausing and steering sub-agents."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from k3code.gateway.server import _HANDLERS
from test_autonomy_gateway import call, make, run_turn, start

NO_GATE = {"autonomy": {"plan_first": False, "proposals": False}}
REPLY = [{"type": "text", "text": "hello back"}]


async def _server(tmp_path, monkeypatch, steps=REPLY):
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    return server


async def _error(server, method: str, params: dict) -> str:
    n = len(server._frames)
    await server._handle_line(json.dumps({"jsonrpc": "2.0", "id": 9, "method": method, "params": params}))
    frame = next(json.loads(x) for x in server._frames[n:] if json.loads(x).get("id") == 9)
    return frame["error"]["message"]


def test_every_method_the_tui_calls_on_its_own_or_from_a_kept_command_exists():
    for method in (
        "shell.exec",
        "session.undo",
        "session.usage",
        "session.status",
        "session.save",
        "reload.mcp",
        "reload.env",
        "skills.reload",
        "delegation.status",
        "delegation.pause",
        "subagent.steer",
    ):
        assert method in _HANDLERS, method


#: Client→server RPCs the TUI is allowed to call without a gateway handler: each has a local fallback.
#: `clarify.lock` (batch clarify) falls back to answering the pending server clarify request directly (#170).
_TUI_RPC_ALLOWLIST = frozenset({"clarify.lock"})


def test_every_rpc_method_the_tui_source_calls_exists_or_has_a_fallback():
    """#170: fail when the TUI calls an RPC the gateway does not implement (dead overlay / missing handler).

    Scans ``tui/src`` for client→server calls (``rpc("method"`` / ``.request("method"``) and asserts each is in
    ``_HANDLERS``, unless allowlisted with a local fallback. Event/case labels and server→client methods are not
    matched: only the two call-site shapes above.
    """
    import re

    root = Path(__file__).resolve().parent.parent.parent / "tui" / "src"
    if not root.is_dir():
        pytest.skip("tui/src not checked out next to core/")
    pat = re.compile(
        r"""(?:\brpc\s*(?:<[^>]*>)?\s*\(\s*|\.request\s*(?:<[^>]*>)?\s*\(\s*)["']([a-z][a-z0-9_.-]+)["']"""
    )
    missing: dict[str, list[str]] = {}
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in (".ts", ".tsx"):
            continue
        if "__tests__" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in pat.finditer(text):
            method = m.group(1)
            if method not in _HANDLERS and method not in _TUI_RPC_ALLOWLIST:
                missing.setdefault(method, []).append(str(path.relative_to(root)))
                if len(missing[method]) > 3:
                    missing[method].append("...")
                    break
    assert not missing, f"TUI calls RPCs the gateway does not implement: {missing}"


async def test_shell_exec_runs_in_the_session_directory_and_keeps_the_hardline(tmp_path, monkeypatch):
    server = await _server(tmp_path, monkeypatch)
    res = await call(server, "shell.exec", {"command": "pwd; echo out; echo err >&2; exit 3"})
    assert res["code"] == 3
    assert res["stdout"].splitlines() == [str(Path(server.session.perms.cwd)), "out"]
    assert "err" in res["stderr"]
    denied = await call(server, "shell.exec", {"command": "rm -rf /"})
    assert denied["code"] == 126 and "hardline" in denied["stderr"]


async def test_undo_drops_the_last_exchange_and_retry_finds_nothing_left(tmp_path, monkeypatch):
    server = await _server(tmp_path, monkeypatch)
    await run_turn(server, "first question")
    await run_turn(server, "second question")
    before = len(server.session.messages)
    res = await call(server, "session.undo", {"session_id": server.session.session_id})
    assert res["removed"] >= 2
    assert len(server.session.messages) == before - res["removed"]
    users = [m["content"] for m in server.session.messages if m["role"] == "user"]
    assert users[-1] == "first question" and "second question" not in users
    stored = server.store.get(server.session.session_id)
    assert len(stored.messages) == len(server.session.messages)  # persisted, survives a restart
    await call(server, "session.undo", {})
    assert await call(server, "session.undo", {}) == {"removed": 0}


async def test_usage_status_and_save_describe_this_session(tmp_path, monkeypatch):
    server = await _server(tmp_path, monkeypatch)
    await run_turn(server, "hello")
    usage = await call(server, "session.usage", {"session_id": server.session.session_id})
    assert usage["calls"] >= 1 and usage["total"] == usage["input"] + usage["output"]
    status = await call(server, "session.status", {})
    assert "m-main" in status["output"] or "model" in status["output"].lower()
    saved = await call(server, "session.save", {})
    data = json.loads(Path(saved["file"]).read_text())
    assert Path(saved["file"]).parent == Path(server.session.perms.cwd)
    assert any(m.get("content") == "hello" for m in data["messages"])


async def test_usage_aggregates_off_the_event_loop(tmp_path, monkeypatch):
    server = await _server(tmp_path, monkeypatch)
    await run_turn(server, "hello")
    expected = await call(server, "session.usage", {"session_id": server.session.session_id})
    loop_thread = threading.get_ident()
    real = server.usage.aggregate

    def on_loop_forbidden(*args, **kwargs):
        assert threading.get_ident() != loop_thread, "usage.aggregate ran on the event loop"
        return real(*args, **kwargs)

    monkeypatch.setattr(server.usage, "aggregate", on_loop_forbidden)

    assert await call(server, "session.usage", {"session_id": server.session.session_id}) == expected
    assert expected["calls"] >= 1


async def test_reloads_answer_without_errors(tmp_path, monkeypatch):
    server = await _server(tmp_path, monkeypatch)
    assert (await call(server, "reload.mcp", {}))["status"] == "reloaded"
    assert isinstance((await call(server, "reload.env", {}))["updated"], int)
    assert isinstance((await call(server, "skills.reload", {}))["output"], str)


async def test_pausing_stops_new_sub_agents_and_steering_needs_a_running_one(tmp_path, monkeypatch):
    server = await _server(tmp_path, monkeypatch)
    assert (await call(server, "delegation.status", {}))["paused"] is False
    assert (await call(server, "delegation.pause", {"paused": True})) == {"paused": True}
    assert (await call(server, "delegation.status", {}))["paused"] is True
    try:
        server.subagents.spawn(server.session, description="x", prompt="y")
        raise AssertionError("spawn must refuse while paused")
    except RuntimeError as exc:
        assert "paused" in str(exc)
    assert (await call(server, "delegation.pause", {"paused": False})) == {"paused": False}
    steer = await call(server, "subagent.steer", {"subagent_id": "nope", "text": "go left"})
    assert steer["status"] == "not_queued"


async def test_the_live_tail_and_the_caps_have_the_shape_the_tui_reads(tmp_path, monkeypatch):
    """The TUI's live view needs ``available: true`` (it said "unavailable" for every child, running or not), and
    the spawn-tree header shows the real concurrency cap (it showed ``d2/0``)."""
    from test_subagents import final, task_call

    steps = [
        task_call("CHILD-A find the answer"),
        final("parent done"),
        {"type": "text", "match": "[agent:worker]", "text": "the answer is 42"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await run_turn(server, "PARENT: delegate it")
    (row,) = (await call(server, "subagent.list", {"session_id": server.session.session_id}))["subagents"]
    tail = await call(server, "subagent.tail", {"subagent_id": row["subagent_id"]})
    assert tail["available"] is True and tail["done"] is True and "the answer is 42" in tail["text"]
    assert tail["truncated"] is False
    assert (await call(server, "subagent.tail", {"subagent_id": "nope"}))["available"] is False
    caps = await call(server, "delegation.status", {})
    assert caps["max_concurrent_children"] == 4 and caps["max_spawn_depth"] == 2


async def test_a_finished_child_row_says_how_long_it_ran(tmp_path, monkeypatch):
    """#170 idle repaint: the TUI times a finished child's linger in the agent strip from ``started_at`` plus
    ``duration_seconds``. Without the duration a child of an earlier turn (known only from this list once the turn's
    events are cleared) never left the strip, and its clock repainted the idle TUI every second for good."""
    from test_subagents import final, task_call

    steps = [
        task_call("CHILD-A find the answer"),
        final("parent done"),
        {"type": "text", "match": "[agent:worker]", "text": "the answer is 42"},
    ]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, tmp_path)
    await run_turn(server, "PARENT: delegate it")
    (row,) = (await call(server, "subagent.list", {"session_id": server.session.session_id}))["subagents"]
    handle = server.subagents.handles[row["subagent_id"]]
    assert row["status"] == "completed"
    assert row["duration_seconds"] == pytest.approx(handle.finished_at - handle.started_at)
    handle.status, handle.finished_at = "running", 0.0  # a running child has no duration yet
    (row,) = (await call(server, "subagent.list", {"session_id": server.session.session_id}))["subagents"]
    assert row["duration_seconds"] is None


async def test_the_command_catalog_lists_the_gateways_commands_for_help_and_alias_resolution(tmp_path, monkeypatch):
    """/help builds its list from this; without it only the TUI's own commands showed and /goal, /loop, /review...
    could not be discovered."""
    server = await _server(tmp_path, monkeypatch)
    cat = await call(server, "commands.catalog", {})
    names = {p[0] for p in cat["pairs"]}
    for command in ("/goal", "/loop", "/schedule", "/review", "/model", "/compact", "/mcp", "/skills", "/doctor"):
        assert command in names, command
    assert all(p[1] for p in cat["pairs"] if p[0] in ("/goal", "/loop")), "every row carries its help text"
    assert cat["canon"]["/compress"] == "/compact" and cat["canon"]["/m"] == "/model"
    assert cat["canon"]["/goal"] == "/goal"
    titles = [c["name"] for c in cat["categories"]]
    assert titles[0] == "Session" and "Autonomy" in titles
    listed = {p[0] for c in cat["categories"] for p in c["pairs"]}
    assert listed == names, "every command is in exactly one category"
    assert isinstance(cat["skill_count"], int)


async def test_focus_mode_from_the_config_reaches_the_tui(tmp_path, monkeypatch):
    server = await _server(tmp_path, monkeypatch)
    assert (await call(server, "config.get", {"key": "focus_view"}))["value"] == "0"
    server.config.display.focus_mode = True  # setup: "Focus mode on by default?" -> yes
    assert (await call(server, "config.get", {"key": "focus_view"}))["value"] == "1"


async def test_config_set_display_field_persists(tmp_path, monkeypatch):
    """config.set with a full display field key (display.focus_mode, display.theme) must persist to the user config,
    like the short-key paths (focus, theme) do: the old generic path only set the field in memory."""
    import yaml

    from k3code.paths import user_config_path

    server = await _server(tmp_path, monkeypatch)
    cfg = user_config_path()
    await call(server, "config.set", {"key": "display.focus_mode", "value": "on"})
    assert server.config.display.focus_mode is True
    assert yaml.safe_load(cfg.read_text())["display"]["focus_mode"] is True
    await call(server, "config.set", {"key": "display.theme", "value": "dark"})
    assert server.config.display.theme == "dark"
    assert yaml.safe_load(cfg.read_text())["display"]["theme"] == "dark"


async def test_focus_mode_is_persisted_to_the_user_config(tmp_path, monkeypatch):
    """/focus must survive a restart: the preference is written to the user config (display.focus_mode), not only
    held in memory. Both the config.set RPC and the /focus command persist it."""
    import yaml

    from k3code.commands.settings_cmd import FocusCommand
    from k3code.paths import user_config_path

    server = await _server(tmp_path, monkeypatch)
    cfg = user_config_path()
    await call(server, "config.set", {"key": "focus", "value": "on"})
    assert server.config.display.focus_mode is True
    assert yaml.safe_load(cfg.read_text())["display"]["focus_mode"] is True  # the config.set path persists
    # the /focus command persists too
    await FocusCommand().handle(server, None, "off")
    assert server.config.display.focus_mode is False
    assert yaml.safe_load(cfg.read_text())["display"]["focus_mode"] is False


async def test_undo_refuses_while_a_turn_runs(tmp_path, monkeypatch):
    import asyncio

    server = await _server(tmp_path, monkeypatch)
    server.session.turn_task = asyncio.get_running_loop().create_future()  # a turn that has not finished
    assert "turn is running" in await _error(server, "session.undo", {})
    server.session.turn_task.set_result(None)


async def test_compress_is_the_gateways_compact(tmp_path, monkeypatch):
    server = await _server(tmp_path, monkeypatch)
    res = await call(server, "slash.exec", {"command": "compress", "session_id": server.session.session_id})
    assert "Unknown command" not in json.dumps(res)
