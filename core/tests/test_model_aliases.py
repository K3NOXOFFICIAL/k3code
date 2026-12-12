"""Real model ids and display aliases: tune.get rows/providers, tune.set alias, display only (requests keep the id)."""

from __future__ import annotations

import pytest
import yaml

import m1cmd_helpers as m1
from k3code import chain_config
from k3code.commands import tune
from k3code.config import ProviderEntry
from k3code.routing.tiers import Tier, TierRouters


def _providers() -> list[ProviderEntry]:
    return [
        ProviderEntry(
            name="a",
            kind="openai",
            base_url="http://a",
            api_key_env="NOPE_A",
            models={"default": "qwen4-35b-unc-intf4", "cheap": "gpt-4o-mini"},
        ),
        ProviderEntry(
            name="b",
            kind="anthropic",
            base_url="http://b",
            api_key_env="NOPE_B",
            models={"default": "claude-sonnet-5-5", "deep": "claude-opus-5-5"},
            aliases={"claude-opus-5-5": "opus"},
        ),
    ]


@pytest.fixture
async def server(tmp_path, monkeypatch):
    srv, _ = m1.make_server(tmp_path, monkeypatch, ["ok"])
    srv.config.providers = _providers()
    assert str(chain_config.config_path()).startswith(str(tmp_path.parent))  # never a real home
    yield srv
    await srv.close()


def _write_config() -> object:
    path = chain_config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"default_model": "default", "providers": [p.model_dump() for p in _providers()]}))
    return path


def _row(snap: dict, key: str) -> dict:
    return next(r for r in snap["models"] if r["key"] == key)


async def test_tune_get_rows_carry_the_real_id_alias_and_label(server, tmp_path):
    snap = (await m1.rpc(server, "tune.get", {}))["result"]
    assert {"id": "qwen4-35b-unc-intf4", "alias": "", "label": "qwen4-35b-unc-intf4"}.items() <= _row(
        snap, "default"
    ).items()
    # provider a has no 'deep' and falls back to its default; the per-provider alias applies to b's opus only
    assert _row(snap, "cheap")["label"] == "gpt-4o-mini"
    assert snap["provider"] == "a"
    a, b = snap["providers"]
    assert a == {
        "name": "a",
        "current": True,
        "authenticated": False,
        "models": 2,
        "key_env": "NOPE_A",
        "warning": "paste NOPE_A to activate",
    }
    assert b["name"] == "b" and b["current"] is False and b["models"] == 2
    sid = await m1.new_session(server, tmp_path)
    await m1.rpc(server, "tune.set", {"session_id": sid, "provider": "b"})
    snap = (await m1.rpc(server, "tune.get", {"session_id": sid}))["result"]
    assert snap["provider"] == "b"
    assert {"id": "claude-opus-5-5", "alias": "opus", "label": "opus"}.items() <= _row(snap, "deep").items()


async def test_tune_set_alias_persists_shows_and_resets(server, tmp_path):
    path = _write_config()
    sid = await m1.new_session(server, tmp_path)
    res = await m1.rpc(
        server,
        "tune.set",
        {"session_id": sid, "alias": {"model_id": "qwen4-35b-unc-intf4", "name": "qwen4-uncensored"}},
    )
    res = res["result"]
    assert res["ok"] and "alias" in res["changed"]
    assert _row(res, "default")["label"] == "qwen4-uncensored" and _row(res, "default")["id"] == "qwen4-35b-unc-intf4"
    assert yaml.safe_load(path.read_text())["model_aliases"] == {"qwen4-35b-unc-intf4": "qwen4-uncensored"}
    assert list(path.parent.glob(path.name + ".bak*"))  # backed up before the write
    assert tune.state_line(server.config, server._session_for(sid)).startswith(
        "Model: qwen4-uncensored (qwen4-35b-unc-intf4, key default) · "
    )
    res = (
        await m1.rpc(server, "tune.set", {"session_id": sid, "alias": {"model_id": "qwen4-35b-unc-intf4", "name": ""}})
    )["result"]
    assert _row(res, "default")["alias"] == "" and _row(res, "default")["label"] == "qwen4-35b-unc-intf4"
    assert "model_aliases" not in yaml.safe_load(path.read_text())


@pytest.mark.parametrize(
    ("alias", "message"),
    [
        ({"model_id": "gpt-4o-mini", "name": "claude-sonnet-5-5"}, "collides"),  # another real id
        ({"model_id": "gpt-4o-mini", "name": "opus"}, "collides"),  # another model's alias
        ({"model_id": "no-such-model", "name": "x"}, "Unknown model id"),
        ({"model_id": "gpt-4o-mini"}, "alias needs"),
    ],
)
async def test_tune_set_rejects_a_bad_alias_and_applies_nothing(server, tmp_path, alias, message):
    path = _write_config()
    before = path.read_text()
    sid = await m1.new_session(server, tmp_path)
    err = (await m1.rpc(server, "tune.set", {"session_id": sid, "model": "cheap", "alias": alias}))["error"]
    assert err["code"] == -32602 and message in err["message"]
    assert server._session_for(sid).stored.model == "default" and path.read_text() == before  # all or nothing


async def test_an_alias_is_display_only_requests_send_the_real_id(server, tmp_path):
    _write_config()
    sid = await m1.new_session(server, tmp_path)
    await m1.rpc(server, "tune.set", {"session_id": sid, "alias": {"model_id": "qwen4-35b-unc-intf4", "name": "q"}})
    assert server.config.model_aliases == {"qwen4-35b-unc-intf4": "q"}
    router = TierRouters(server.providers, server.config).get(Tier.MAIN)
    sent = [entry.model for entry in router.chain]
    assert sent[0] == "qwen4-35b-unc-intf4" and "q" not in sent and "opus" not in sent


async def test_model_command_and_provider_options_show_the_label(server, tmp_path):
    sid = await m1.new_session(server, tmp_path)
    server.config.model_aliases = {"qwen4-35b-unc-intf4": "qwen4-uncensored"}
    res = await m1.cmd(server, "/model", sid)
    assert res["message"] == "Current model: qwen4-uncensored (qwen4-35b-unc-intf4, key default)"
    opts = (await m1.rpc(server, "model.options", {"session_id": sid}))["result"]["providers"]
    assert opts[0]["labels"] == {"default": "qwen4-uncensored", "cheap": "gpt-4o-mini"}
    assert opts[1]["labels"]["deep"] == "opus"
