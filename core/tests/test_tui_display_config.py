"""TUI display settings (/indicator, /statusbar, /battery, /pet, ...) go through config.set and survive a restart."""

from __future__ import annotations

import pytest

from k3code.confio import backups, read_yaml
from k3code.paths import user_config_path
from test_permissions_gateway import call, make_server


async def test_indicator_set_get_and_saved(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    r = await call(server, "config.set", {"key": "indicator", "value": "ascii"})
    assert r == {"ok": True, "key": "indicator", "value": "ascii"}
    assert (await call(server, "config.get", {"key": "indicator"}))["value"] == "ascii"
    full = await call(server, "config.get", {"key": "full"})
    assert full["config"]["display"]["tui_status_indicator"] == "ascii"
    assert read_yaml(user_config_path())["display"]["tui_status_indicator"] == "ascii"


async def test_a_display_set_keeps_the_comments_of_the_config(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    cfg = user_config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("# my config\ndisplay:\n  # quiet screen\n  focus_mode: false  # for demos\n  battery: true\n")
    await call(server, "config.set", {"key": "focus", "value": "on"})
    await call(server, "config.set", {"key": "battery", "value": "off"})
    assert cfg.read_text() == (
        "# my config\ndisplay:\n  # quiet screen\n  focus_mode: true  # for demos\n  battery: false\n"
    )
    assert backups(cfg) == []  # a display toggle makes no backup


@pytest.mark.parametrize(
    ("key", "value", "field", "stored", "wire"),
    [
        ("battery", "on", "battery", True, "on"),
        ("mouse", False, "mouse_tracking", False, "off"),
        ("density", "off", "tui_compact", False, "off"),
        ("session_strip", "off", "tui_session_strip", False, "off"),
        ("view_goal", "off", "tui_goal_bar", False, "off"),
        ("view_todo", "off", "tui_todo_view", False, "off"),
        ("view_pin", "off", "tui_todo_pin", False, "off"),
        ("view_collapsed", "on", "tui_view_collapsed", True, "on"),
        ("view_rows", "all", "tui_todo_rows", "all", "all"),
        ("agents_view", "on", "tui_start_agents_view", True, "on"),
        ("statusbar", "top", "tui_statusbar", "top", "top"),
        ("theme", "dark", "tui_theme", "dark", "dark"),
        ("pet", "off", "pet", "off", "off"),
    ],
)
async def test_tui_keys_map_to_display_fields(tmp_path, monkeypatch, key, value, field, stored, wire):
    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    r = await call(server, "config.set", {"key": key, "value": value})
    assert r["value"] == wire
    assert server.config.display.model_dump()[field] == stored


async def test_details_section_override(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    await call(server, "config.set", {"key": "details_mode.tools", "value": "hidden"})
    assert server.config.display.model_dump()["sections"] == {"tools": "hidden"}
    await call(server, "config.set", {"key": "details_mode.tools", "value": ""})
    assert server.config.display.model_dump()["sections"] == {}


async def test_bad_bool_is_an_error(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    with pytest.raises(Exception):  # noqa: B017 - the helper raises on a JSON-RPC error reply
        await call(server, "config.set", {"key": "battery", "value": "maybe"})


async def test_reasoning_show_hide_and_level(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, ["ok"], monkeypatch)
    r = await call(server, "config.set", {"key": "reasoning", "value": "hide"})
    assert r["value"] == "hide"
    assert read_yaml(user_config_path())["display"]["show_reasoning"] is False
    sid = (await call(server, "session.create", {"cwd": str(tmp_path)}))["session_id"]
    r = await call(server, "config.set", {"key": "reasoning", "value": "xhigh", "session_id": sid})
    assert r["value"] == "xhigh"
    assert server._session_for(sid).reasoning_effort == "xhigh"
    assert (await call(server, "config.set", {"key": "reasoning", "value": "", "session_id": sid}))["value"] == "xhigh"
    with pytest.raises(Exception):  # noqa: B017
        await call(server, "config.set", {"key": "reasoning", "value": "loud", "session_id": sid})
