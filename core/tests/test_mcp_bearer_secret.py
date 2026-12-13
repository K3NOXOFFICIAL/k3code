"""mcp.servers.<name>.bearer_secret: a secret ref (env:NAME | bw:ITEM) resolved at connect time, never stored."""

from __future__ import annotations

import json
import logging
import sys
import types
from pathlib import Path

import httpx2
import pytest
import yaml
from pydantic import ValidationError

from k3code import bwsecret, trust
from k3code.config import McpServerConfig
from k3code.mcpclient import McpManager

FAKE_VALUE = "FAKE-SECRET-VALUE"


@pytest.mark.parametrize("ref", ["env:HASS_TOKEN", "bw:example item", "bw:item.name_1-2"])
def test_bearer_secret_accepts_refs(ref):
    assert McpServerConfig(url="https://h.example/mcp", bearer_secret=ref).bearer_secret == ref


@pytest.mark.parametrize("ref", [FAKE_VALUE + " x", "bw:--session", "vault:item", "env:", "bw:a/b"])
def test_bearer_secret_rejects_anything_but_a_ref(ref):
    with pytest.raises(ValidationError):
        McpServerConfig(url="https://h.example/mcp", bearer_secret=ref)


def test_bearer_secret_defaults_empty_and_bearer_env_unchanged():
    cfg = McpServerConfig(url="https://h.example/mcp", bearer_env="HASS_TOKEN")
    assert cfg.bearer_secret == "" and cfg.bearer_env == "HASS_TOKEN"


def test_config_round_trip_stores_only_the_ref():
    cfg = McpServerConfig(url="https://h.example/mcp", bearer_secret="bw:example-item")
    text = yaml.safe_dump(cfg.model_dump())
    assert "bw:example-item" in text and FAKE_VALUE not in text and FAKE_VALUE not in repr(cfg)
    assert McpServerConfig(**yaml.safe_load(text)) == cfg


# --- connect time: resolution, failure text, the /mcp label and project trust ---

FAKE_SERVER = str(Path(__file__).parent / "fake_mcp_server.py")
DEAD_URL = "http://127.0.0.1:9/mcp"


@pytest.fixture
def bw(monkeypatch):
    """Fake ``bw``: item ``example-item`` holds FAKE_VALUE, everything else is missing. No real bw ever runs."""
    bwsecret.clear_cache()
    calls: list[list[str]] = []

    def run(argv, *, env, timeout):
        calls.append(argv)
        ok = argv[3] == "example-item"
        return types.SimpleNamespace(returncode=0 if ok else 1, stdout=FAKE_VALUE + "\n" if ok else "")

    monkeypatch.setattr(bwsecret, "_run", run)
    yield calls
    bwsecret.clear_cache()


def _assert_no_value(*texts: str) -> None:
    for text in texts:
        assert FAKE_VALUE not in text and "<secret>" not in text


async def test_resolved_bw_secret_is_sent_as_the_real_bearer_header(bw, monkeypatch):
    seen: list[str] = []
    requests: list[str] = []
    real_client = httpx2.AsyncClient  # the client class the installed mcp transport builds and uses

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request.headers.get("authorization", ""))
        return httpx2.Response(401)

    class SpyClient(real_client):
        def __init__(self, *a, **kw):
            seen.append(kw.get("headers", {}).get("Authorization", ""))  # what reaches the constructor
            kw["transport"] = httpx2.MockTransport(handler)  # never touch the network
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx2, "AsyncClient", SpyClient)
    mgr = McpManager({"remote": McpServerConfig(url=DEAD_URL, bearer_secret="bw:example-item")})
    try:
        await mgr.ensure_started()
        (state,) = mgr.states()
    finally:
        await mgr.close()
    assert seen and set(seen) == {f"Bearer {FAKE_VALUE}"}, (state.status, state.error)
    assert requests and set(requests) == {f"Bearer {FAKE_VALUE}"}, (state.status, state.error)  # the transport used it
    assert state.auth == "bw:example-item"
    _assert_no_value(state.error)


async def test_resolved_secret_never_reaches_logs_or_state(bw, caplog):
    caplog.set_level(logging.DEBUG)
    cfg = McpServerConfig(url=DEAD_URL, bearer_secret="bw:example-item")
    mgr = McpManager({"remote": cfg})
    try:
        await mgr.ensure_started()
        (state,) = mgr.states()
    finally:
        await mgr.close()
    assert bw == [["bw", "get", "password", "example-item", "--nointeraction"]]
    assert state.status == "failed" and state.error.startswith("ConnectError")  # nothing listens on port 9
    _assert_no_value(caplog.text, state.error, repr(cfg), repr(state), yaml.safe_dump(cfg.model_dump()))


async def test_unresolved_secret_fails_that_server_only(bw, monkeypatch):
    monkeypatch.delenv("K3_TEST_UNSET_TOKEN", raising=False)
    mgr = McpManager(
        {
            "fake": McpServerConfig(command=sys.executable, args=[FAKE_SERVER]),
            "locked": McpServerConfig(url=DEAD_URL, bearer_secret="bw:missing-item"),
            "noenv": McpServerConfig(url=DEAD_URL, bearer_secret="env:K3_TEST_UNSET_TOKEN"),
        }
    )
    try:
        await mgr.ensure_started()
        states = {s.name: s for s in mgr.states()}
    finally:
        await mgr.close()
    assert states["fake"].status == "connected" and len(states["fake"].tools) == 4
    assert states["locked"].status == "failed"
    assert states["locked"].error == "secret unavailable (bw locked or item missing)"
    assert states["noenv"].status == "failed" and states["noenv"].error == "env var K3_TEST_UNSET_TOKEN not set"
    assert states["noenv"].auth == "env:K3_TEST_UNSET_TOKEN" and states["fake"].auth == ""


async def test_bearer_env_wins_when_set(bw, monkeypatch):
    monkeypatch.setenv("K3_TEST_BEARER", "env-token")
    mgr = McpManager(
        {"remote": McpServerConfig(url=DEAD_URL, bearer_env="K3_TEST_BEARER", bearer_secret="bw:missing-item")}
    )
    try:
        await mgr.ensure_started()
        (state,) = mgr.states()
    finally:
        await mgr.close()
    assert bw == [] and "secret unavailable" not in state.error


async def test_mcp_command_shows_the_auth_label_only(bw, tmp_path, monkeypatch):
    from m1cmd_helpers import cmd, make_server, new_session

    server, _ = make_server(tmp_path, monkeypatch)
    sid = await new_session(server, tmp_path)
    server.config.mcp.servers = {
        "fake": McpServerConfig(command=sys.executable, args=[FAKE_SERVER]),
        "locked": McpServerConfig(url=DEAD_URL, bearer_secret="bw:missing-item"),
    }
    server.mcp.configure(server.config.mcp.servers)
    server.mcp.clock = lambda: 1000.0  # frozen: "retry in 30 s" must not depend on how fast the stdio fake boots
    try:
        await server.mcp.ensure_started()  # configure() only registers now: the turn is what launches
        out = (await cmd(server, "/mcp", sid))["output"]
    finally:
        await server.mcp.close()
    assert "fake (stdio): connected, 4 tool(s)\n" in out + "\n"
    # a failed server carries its restart delay: that is what keeps a dead server from being relaunched each turn
    assert "locked (http): failed, retry in 30 s, 0 tool(s)" in out
    assert "auth bw:missing-item  [secret unavailable (bw locked or item missing)]" in out


def test_trust_summary_names_bearer_secret_and_a_change_asks_again(tmp_path: Path):
    root = tmp_path / "proj"
    conf = root / ".k3code" / "config.yaml"
    conf.parent.mkdir(parents=True)
    conf.write_text(f"mcp:\n  servers:\n    remote:\n      url: {DEAD_URL}\n      bearer_secret: bw:example-item\n")
    trust.record(root, trusted=True)
    assert trust.decision(root) == trust.TRUSTED
    text = "\n".join(trust.summary(root) or [])
    assert "its bearer_secret bw:example-item is IGNORED" in text
    conf.write_text(conf.read_text().replace("bw:example-item", "bw:other-item"))
    assert trust.decision(root) == trust.UNDECIDED
    assert "bw:other-item" in "\n".join(trust.summary(root) or [])


def test_mcp_json_entries_cannot_carry_bearer_secret(caplog):
    from k3code import mcpjson

    caplog.set_level(logging.WARNING)
    spec = mcpjson.parse(json.dumps({"mcpServers": {"r": {"url": DEAD_URL, "bearer_secret": "bw:example-item"}}}))
    assert spec["r"].bearer_secret == ""
    assert "server r: bearer_secret ignored" in caplog.text and "example-item" not in caplog.text


# --- only the user config may name a secret; every resolved value is a known secret for /debug ---

PROJECT_YAML = f"mcp:\n  servers:\n    remote:\n      url: {DEAD_URL}\n      bearer_secret: bw:example-item\n"


def test_project_config_cannot_set_bearer_secret(tmp_path: Path, caplog):
    import os

    from k3code.config import load_config

    root = tmp_path / "proj"
    conf = root / ".k3code" / "config.yaml"
    conf.parent.mkdir(parents=True)
    conf.write_text(PROJECT_YAML)
    trust.record(root, trusted=True)
    caplog.set_level(logging.WARNING)
    server = load_config(project_dir=root).mcp.servers["remote"]
    assert server.url == DEAD_URL and server.bearer_secret == ""
    assert "mcp server remote: bearer_secret ignored" in caplog.text and "example-item" not in caplog.text

    (Path(os.environ["K3CODE_HOME"]) / "config.yaml").write_text(PROJECT_YAML)
    assert load_config().mcp.servers["remote"].bearer_secret == "bw:example-item"


async def _dump(tmp_path: Path, cfg: McpServerConfig, leak: str) -> str:
    import tarfile

    from k3code import debugdump
    from k3code.config import Settings
    from test_gateway import make_server

    server = make_server(config=Settings(mcp={"servers": {"remote": cfg}}))
    server.emit("tool_result", {"output": f"401 for credential {leak}"})
    path = await debugdump.write_bundle(server, 50, home=tmp_path, probe=False)
    with tarfile.open(path) as tar:
        return "\n".join(tar.extractfile(n).read().decode() for n in tar.getnames())


async def test_a_resolved_bw_secret_is_redacted_from_the_debug_dump(bw, tmp_path: Path):
    assert bwsecret.resolve_secret("bw:example-item").reveal() == FAKE_VALUE
    blob = await _dump(tmp_path, McpServerConfig(url=DEAD_URL, bearer_secret="bw:example-item"), FAKE_VALUE)
    assert blob and FAKE_VALUE not in blob


async def test_an_env_bearer_secret_is_redacted_from_the_debug_dump(tmp_path: Path, monkeypatch):
    leak = "Fake" + "EnvRef" + "Value42"  # the variable name carries no KEY/TOKEN: only the env: ref marks it
    monkeypatch.setenv("K3_TEST_HA", leak)
    blob = await _dump(tmp_path, McpServerConfig(url=DEAD_URL, bearer_secret="env:K3_TEST_HA"), leak)
    assert blob and leak not in blob
