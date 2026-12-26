"""Sessions of one gateway are independent: a model, provider, effort, context window or compaction limit chosen in one
session, also as the new default, never changes what another session that exists already runs on."""

from __future__ import annotations

import asyncio

import pytest
import yaml

import m1cmd_helpers as m1
from k3code import chain_config
from k3code.config import ProviderEntry, Settings
from k3code.gateway.server import GatewayServer
from k3code.gateway.sessions import SessionStore
from k3code.providers.types import Message
from k3code.routing.tiers import TaskKind, Tier


def _entries() -> list[ProviderEntry]:
    models = {"default": "gpt-5.1", "cheap": "gpt-4o-mini"}
    return [
        ProviderEntry(name=n, kind="openai", base_url=f"http://{n}", api_key_env="NOPE", models=models)
        for n in ("a", "b")
    ]


@pytest.fixture
async def gateway(tmp_path, monkeypatch):
    server, _ = m1.make_server(tmp_path, monkeypatch, ["ok"])
    server.config.providers = _entries()
    server.router = None  # the real routers of these two blocks, not the helper's scripted one
    server._oneshot_routers = {}  # type: ignore[attr-defined]
    path = chain_config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [e.model_dump(include={"name", "kind", "base_url", "api_key_env", "models"}) for e in _entries()]
    path.write_text(yaml.safe_dump({"default_model": "default", "providers": rows}))
    yield server
    await server.close()


async def _pair(server, tmp_path):
    return [server._session_for(await m1.new_session(server, tmp_path)) for _ in range(2)]


def _view(server, live) -> dict:
    """Everything a session's next turn is decided by."""
    chain = server.routers_for(live.session_id).get(Tier.MAIN).chain
    return {
        "model": live.stored.model,
        "provider": live.stored.provider,
        "effort": live.reasoning_effort,
        "sends_to": (chain[0].provider.name, chain[0].model),
        "side_call": server._router_for(None, live.session_id).chain[0].provider.name,
        "window": server._context_max(live),
        "compaction": server.autocompact_policy(live),
    }


CHANGES = [
    "/model cheap",
    "/model cheap --global",
    "/provider b",
    "/tune effort high",
    "/tune cheap high --global",
    "/autocompact 9k",
    "/autocompact 9k --global",
    "/autocompact off --global",
]


@pytest.mark.parametrize("line", CHANGES)
async def test_a_change_in_one_session_leaves_the_other_alone(gateway, tmp_path, line):
    one, other = await _pair(gateway, tmp_path)
    mine, theirs = _view(gateway, one), _view(gateway, other)
    out = await m1.cmd(gateway, line, one.session_id)
    assert _view(gateway, one) != mine, out
    assert _view(gateway, other) == theirs


@pytest.mark.parametrize("scope", ["session", "default"])
async def test_a_context_window_belongs_to_the_session_it_was_set_in(gateway, tmp_path, scope):
    one, other = await _pair(gateway, tmp_path)
    theirs = _view(gateway, other)
    window = {"model_id": "gpt-5.1", "tokens": 50_000}
    params = {"session_id": one.session_id, "scope": scope, "context_window": window}
    assert "result" in await m1.rpc(gateway, "tune.set", params)
    assert gateway._context_max(one) == 50_000 and _view(gateway, other) == theirs
    fresh = gateway._session_for(await m1.new_session(gateway, tmp_path))
    assert (gateway._context_max(fresh) == 50_000) is (scope == "default")


async def test_another_sessions_turn_does_not_move_a_side_call(gateway, tmp_path):
    one, other = await _pair(gateway, tmp_path)
    await m1.cmd(gateway, "/provider b", one.session_id)
    gateway._ensure_router(one.stored.model, one.stored.provider)  # a turn of `one` is the last one that ran
    assert _view(gateway, other)["sends_to"][0] == "a" and _view(gateway, other)["side_call"] == "a"
    assert _view(gateway, one)["sends_to"][0] == "b" and _view(gateway, one)["side_call"] == "b"


async def test_a_new_order_of_the_providers_leaves_a_session_on_its_own(gateway, tmp_path):
    one, _ = await _pair(gateway, tmp_path)
    gateway.config.providers = list(reversed(_entries()))
    gateway.config.default_model = "cheap"
    assert _view(gateway, one)["sends_to"] == ("a", "gpt-5.1")


async def test_the_settings_survive_a_restart_of_the_gateway(gateway, tmp_path):
    one, other = await _pair(gateway, tmp_path)
    for live in (one, other):
        live.stored.messages = [{"role": "user", "content": "hi"}]
    await m1.cmd(gateway, "/provider b", one.session_id)
    await m1.cmd(gateway, "/autocompact 9k --global", one.session_id)
    gateway.store.save(other.stored)
    want = [_view(gateway, one), _view(gateway, other)]
    ids = [one.session_id, other.session_id]
    gateway.live.clear()
    for sid in ids:
        assert "result" in await m1.rpc(gateway, "session.resume", {"session_id": sid})
    assert [_view(gateway, gateway.live[sid]) for sid in ids] == want


@pytest.mark.parametrize("line", ["/model cheap", "/provider b", "/tune effort high", "/autocompact 9k --global"])
async def test_a_session_that_is_gone_changes_nothing(gateway, tmp_path, line):
    one, other = await _pair(gateway, tmp_path)
    before = [_view(gateway, one), _view(gateway, other)]
    text = chain_config.config_path().read_text()
    await m1.cmd(gateway, line, "no-such-session")
    assert [_view(gateway, one), _view(gateway, other)] == before
    assert gateway.config.default_model == "default" and chain_config.config_path().read_text() == text


async def test_tune_set_for_a_session_that_is_gone_is_an_error(gateway, tmp_path):
    one, _ = await _pair(gateway, tmp_path)
    before = _view(gateway, one)
    res = await m1.rpc(gateway, "tune.set", {"session_id": "no-such-session", "model": "cheap"})
    assert res["error"]["code"] == -32602
    assert _view(gateway, one) == before and gateway.config.default_model == "default"


async def test_a_session_saved_by_an_older_version_keeps_what_it_ran_on(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "old.db")
    old = store.create(cwd=str(tmp_path))
    old.messages = [{"role": "user", "content": "hi"}]
    old.model, old.provider, old.meta = "", "", {}
    store.save(old)
    stamp = store.get(old.session_id).updated_at
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    server = GatewayServer(config=Settings(providers=_entries()), store=store)
    server.config.default_provider, server.config.default_model = "b", "cheap"  # another session's new defaults
    server.config.context = {"compact_at_tokens": 9000}
    row = store.get(old.session_id)
    assert (row.model, row.provider, row.updated_at) == ("default", "a", stamp)
    assert row.meta["defaults"]["autocompact"]["tokens"] != 9000
    await server.close()


async def test_a_session_whose_provider_is_gone_moves_once(gateway, tmp_path):
    one, _ = await _pair(gateway, tmp_path)
    gateway.config.providers = [e for e in _entries() if e.name == "b"]
    one._pin_settings()
    assert one.stored.provider == "b"
    gateway.config.providers = [_entries()[1], _entries()[0]]
    gateway.config.default_provider = "a"
    one._pin_settings()
    assert one.stored.provider == "b"


async def test_a_renamed_provider_keeps_its_sessions(gateway, tmp_path):
    one, other = await _pair(gateway, tmp_path)
    await m1.cmd(gateway, "/provider b", one.session_id)
    one.stored.messages = [{"role": "user", "content": "hi"}]
    gateway.store.save(one.stored)
    gateway.store.rename_provider("b", "c")
    assert gateway.store.get(one.session_id).provider == "c"


async def test_side_calls_of_two_sessions_at_once_are_booked_on_their_own_provider(gateway, tmp_path):
    one, other = await _pair(gateway, tmp_path)
    await m1.cmd(gateway, "/provider b", one.session_id)

    class Slow(m1.TextProvider):
        def __init__(self, name: str) -> None:
            super().__init__()
            self.name = name

        async def stream(self, *args, **kwargs):
            await asyncio.sleep(0.05)
            async for event in super().stream(*args, **kwargs):
                yield event

    gateway._router_for(None, one.session_id)  # builds the real providers once
    gateway._ensure_router()
    providers = [Slow("a"), Slow("b")]
    gateway.providers = providers
    gateway._router_cache, gateway.router = {}, None
    ask = [Message(role="user", content="x")]
    await asyncio.gather(
        *(
            gateway.model_caller.complete(TaskKind.TITLE, ask, session_id=live.session_id, max_tokens=5)
            for live in (one, other)
        )
    )
    booked = {r["session"]: r["provider"] for r in gateway.usage.rows() if r["kind"] == "call"}
    assert booked == {one.session_id: "b", other.session_id: "a"}
