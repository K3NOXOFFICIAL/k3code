"""Editable context window per real model id (``context_windows``, set by ``tune.set context_window``): it wins over
the configured/family window, so the compaction threshold follows it; 0 removes it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

import m1cmd_helpers as m1
from k3code.context_budget import compact_threshold, context_window
from test_auto_compaction import Recording, seed
from test_model_aliases import _row, _write_config
from test_model_aliases import server as server  # noqa: F401 - the fixture


def test_override_wins_over_config_and_family_windows():
    cfg = SimpleNamespace(models={"my-local": {"context_window": 65_536}}, context={}, context_windows={})
    assert context_window(cfg, "my-local") == 65_536 and compact_threshold(cfg, "claude-x") == 140_000
    cfg.context_windows = {"my-local": 32_000, "claude-x": 100_000}
    assert context_window(cfg, "my-local") == 32_000
    assert compact_threshold(cfg, "claude-x") == 70_000  # 0.7 of the override, not of the family's 200k


async def test_the_override_decides_when_a_session_is_compacted(tmp_path, monkeypatch):
    provider = Recording()
    server, live = await seed(tmp_path, monkeypatch, provider, context={"keep_messages": 6})
    model = server._active_model(live)
    server.config.models = {model: {"context_window": 1_000_000}}  # ~8k tokens of history: far below 70%
    assert await server._maybe_compact(live) == 0
    server.config.context_windows = {model: 10_000}  # a new default leaves a session that exists alone
    assert await server._maybe_compact(live) == 0
    live.stored.meta["context_windows"] = {model: 10_000}  # 70% = 7000 tokens: over it
    assert await server._maybe_compact(live) > 0
    await server.close()


async def test_tune_set_context_window_shows_and_resets_for_the_session(server, tmp_path):  # noqa: F811
    path = _write_config()
    before = path.read_text()
    sid = await m1.new_session(server, tmp_path)
    snap = (await m1.rpc(server, "tune.get", {"session_id": sid}))["result"]
    assert _row(snap, "cheap")["context_window"] == {"value": 128_000, "custom": False}
    window = {"model_id": "gpt-4o-mini", "tokens": 64_000}
    res = (await m1.rpc(server, "tune.set", {"session_id": sid, "context_window": window}))["result"]
    assert res["ok"] and "context_window" in res["changed"]
    assert _row(res, "cheap")["context_window"] == {"value": 64_000, "custom": True}
    live = server._session_for(sid)
    assert compact_threshold(server.config_for(live), "gpt-4o-mini") == 44_800
    assert path.read_text() == before and not server.config.context_windows  # the shared config is left alone
    reset = {"model_id": "gpt-4o-mini", "tokens": 0}
    res = (await m1.rpc(server, "tune.set", {"session_id": sid, "context_window": reset}))["result"]
    assert _row(res, "cheap")["context_window"] == {"value": 128_000, "custom": False}


async def test_tune_set_context_window_as_the_default_is_saved_in_the_config(server, tmp_path):  # noqa: F811
    path = _write_config()
    sid = await m1.new_session(server, tmp_path)
    window = {"model_id": "gpt-4o-mini", "tokens": 64_000}
    params = {"session_id": sid, "scope": "default", "context_window": window}
    res = (await m1.rpc(server, "tune.set", params))["result"]
    assert res["ok"] and _row(res, "cheap")["context_window"] == {"value": 64_000, "custom": True}
    assert yaml.safe_load(path.read_text())["context_windows"] == {"gpt-4o-mini": 64_000}
    assert list(path.parent.glob(path.name + ".bak*"))  # backed up before the write
    params["context_window"] = {**window, "tokens": 0}
    res = (await m1.rpc(server, "tune.set", params))["result"]
    assert _row(res, "cheap")["context_window"] == {"value": 128_000, "custom": False}
    assert "context_windows" not in yaml.safe_load(path.read_text())


@pytest.mark.parametrize(
    ("window", "message"),
    [
        ({"model_id": "no-such-model", "tokens": 1000}, "Unknown model id"),
        ({"model_id": "gpt-4o-mini", "tokens": -1}, "tokens"),
        ({"model_id": "gpt-4o-mini", "tokens": "big"}, "context_window needs"),
        ({"model_id": "gpt-4o-mini", "tokens": True}, "context_window needs"),
        ({"tokens": 1000}, "context_window needs"),
    ],
)
async def test_tune_set_rejects_a_bad_context_window_and_applies_nothing(server, tmp_path, window, message):  # noqa: F811
    path = _write_config()
    before = path.read_text()
    sid = await m1.new_session(server, tmp_path)
    err = (await m1.rpc(server, "tune.set", {"session_id": sid, "model": "cheap", "context_window": window}))["error"]
    assert err["code"] == -32602 and message in err["message"]
    assert server._session_for(sid).stored.model == "default" and path.read_text() == before  # all or nothing
    assert not server.config.context_windows
