"""The /provider edit form (gateway side): ``provider.get`` and ``provider.edit``.

``provider.edit`` rewrites one provider block's models and base URL and the ``models.<id>.context_window`` table in
config.yaml, and the running gateway uses the new windows at once; the API key is never read back or written."""

from __future__ import annotations

import pytest
import yaml

import m1cmd_helpers as m1
from k3code import chain_config, context_budget
from k3code.config import ProviderEntry
from k3code.routing.tiers import router_options

KEY = "-".join(("sk", "edit", "0123456789abcdef"))  # built at run time: no key-like literal (gitleaks)


@pytest.fixture
async def server(tmp_path, monkeypatch):
    monkeypatch.delenv("K3CODE_PROJECT_DIR", raising=False)
    monkeypatch.setenv("FIRST_KEY", KEY)
    srv, _ = m1.make_server(tmp_path, monkeypatch, ["ok"])
    path = chain_config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    first = {"name": "first", "kind": "openai", "base_url": "http://first/v1", "api_key_env": "FIRST_KEY"}
    models = {"default": "m1", "cheap": ["m2", "m3"]}
    path.write_text(
        yaml.safe_dump({"providers": [{**first, "models": models}], "models": {"m2": {"context_window": 8192}}})
    )
    srv.config.providers = [ProviderEntry(**first, api_key=KEY, models=models)]
    srv.config.models = {"m2": {"context_window": 8192}}
    monkeypatch.chdir(tmp_path)  # reload_providers reads the project config of the cwd: none
    yield srv
    await srv.close()


async def _ok(server, method: str, params: dict) -> dict:
    res = await m1.rpc(server, method, params)
    assert "result" in res, res
    return res["result"]


async def _err(server, method: str, params: dict) -> str:
    res = await m1.rpc(server, method, params)
    assert "error" in res, res
    assert res["error"]["code"] == -32602
    return res["error"]["message"]


def _disk() -> dict:
    return yaml.safe_load(chain_config.config_path().read_text())


async def test_get_lists_models_and_windows_never_the_key(server):
    res = await _ok(server, "provider.get", {"name": "first"})
    assert res == {
        "name": "first",
        "kind": "openai",
        "base_url": "http://first/v1",
        "models": {"default": "m1", "cheap": ["m2", "m3"]},
        "context_windows": {"m1": None, "m2": 8192, "m3": None},
    }
    assert KEY not in str(res)


async def test_edit_round_trip_models_url_and_windows(server):
    res = await _ok(
        server,
        "provider.edit",
        {
            "name": "first",
            "models": {"default": "m4", "cheap": "m2"},  # m1 and m3 removed
            "base_url": "https://second.example/v1/",
            "context_windows": {"m4": 64000, "m2": None},  # m2's override cleared
        },
    )
    block = _disk()["providers"][0]
    assert block["models"] == {"default": "m4", "cheap": "m2"}
    assert block["base_url"] == "https://second.example/v1"
    assert block["api_key_env"] == "FIRST_KEY"
    assert _disk()["models"] == {"m4": {"context_window": 64000}}
    assert res["provider"]["context_windows"] == {"m2": None, "m4": 64000}
    assert res["backup"]
    text = chain_config.config_path().read_text()
    assert KEY not in text and KEY not in str(res)


async def test_edit_takes_effect_without_a_restart(server):
    assert context_budget.context_window(server.config, "m1") != 50000
    await _ok(server, "provider.edit", {"name": "first", "context_windows": {"m1": 50000}})
    assert server.config.models["m1"] == {"context_window": 50000}
    assert context_budget.context_window(server.config, "m1") == 50000
    assert router_options(server.config)["context_windows"]["m1"] == 50000
    assert server.config.providers[0].api_key == KEY  # the reload keeps the key from the environment


async def test_clearing_the_last_window_drops_the_models_table(server):
    await _ok(server, "provider.edit", {"name": "first", "context_windows": {"m2": None}})
    assert "models" not in _disk()
    assert context_budget.context_window(server.config, "m2") != 8192


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"name": "nope"}, "Unknown provider: nope (valid: first)"),
        ({"name": "first", "context_windows": {"m1": 0}}, "context_windows.m1"),
        ({"name": "first", "context_windows": {"m1": 10**12}}, "context_windows.m1"),
        ({"name": "first", "context_windows": {"m1": "big"}}, "context_windows.m1"),
        ({"name": "first", "context_windows": {"m1": True}}, "context_windows.m1"),
        ({"name": "first", "models": {}}, "models: at least one"),
        ({"name": "first", "models": {"default": "a b"}}, "models.default"),
        ({"name": "first", "models": {"default": []}}, "models.default"),
        ({"name": "first", "base_url": "ftp://x"}, "base URL must start with http"),
    ],
)
async def test_bad_edits_are_clean_errors_and_write_nothing(server, params, message):
    before = chain_config.config_path().read_text()
    assert message in await _err(server, "provider.edit", params)
    assert chain_config.config_path().read_text() == before
