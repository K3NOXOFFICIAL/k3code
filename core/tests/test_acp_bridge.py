"""k3code.acp_bridge: permission mapping, the agent's environment, config layering and agent_run registration."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from k3code import acp_bridge
from k3code.acp_bridge import agent_env, map_request, permission_handler, register_agent_tools, run_agent
from k3code.acp_client import AcpError
from k3code.config import AcpAgentConfig, Settings, load_config
from k3code.permissions.engine import Decision

FAKE = Path(__file__).parent / "fixtures" / "fake_acp_agent.py"


def _req(kind: str, raw: dict[str, Any] | None) -> dict[str, Any]:
    call: dict[str, Any] = {"toolCallId": "t1", "title": "x", "kind": kind}
    if raw is not None:
        call["rawInput"] = raw
    return {"sessionId": "s", "toolCall": call, "options": []}


class Perms:
    def __init__(self, action: str) -> None:
        self.action = action
        self.calls: list[tuple[str, dict[str, Any], bool]] = []

    def decide(self, tool: str, args: dict[str, Any], *, headless: bool = False) -> Decision:
        self.calls.append((tool, args, headless))
        return Decision(action=self.action)  # type: ignore[arg-type]


class Approver:
    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.asked: list[str] = []

    async def __call__(self, tool: str, args: dict[str, Any], decision: Any) -> bool:
        self.asked.append(tool)
        return self.answer


def test_map_request_kinds():
    assert map_request(_req("execute", {"command": "ls"})) == ("bash", {"command": "ls"})
    assert map_request(_req("edit", {"file_path": "a.py"}))[0] == "write"
    assert map_request(_req("read", {"path": "a.py"}))[0] == "read"
    assert map_request(_req("fetch", {"url": "https://example.org"})) == ("web_fetch", {"url": "https://example.org"})
    assert map_request(_req("execute", None)) is None
    assert map_request(_req("think", {"x": 1})) is None


async def test_deny_rule_rejects():
    approve = Approver(True)
    perms = Perms("deny")
    answer = await permission_handler(perms, approve, headless=False, agent="a")(_req("execute", {"command": "rm x"}))
    assert answer == "reject"
    assert perms.calls == [("bash", {"command": "rm x"}, False)]
    assert approve.asked == []


async def test_allow_rule_allows_without_asking():
    approve = Approver(False)
    answer = await permission_handler(Perms("allow"), approve, headless=False, agent="a")(
        _req("execute", {"command": "ls"})
    )
    assert answer == "allow"
    assert approve.asked == []


async def test_ask_goes_to_the_approval_callback():
    approve = Approver(True)
    handler = permission_handler(Perms("ask"), approve, headless=False, agent="a")
    assert await handler(_req("execute", {"command": "ls"})) == "allow"
    assert approve.asked == ["bash"]


async def test_headless_ask_rejects():
    approve = Approver(True)
    perms = Perms("ask")
    assert await permission_handler(perms, approve, headless=True, agent="a")(_req("edit", {"path": "f"})) == "reject"
    assert perms.calls[0][2] is True
    assert approve.asked == []


async def test_unknown_kind_asks_even_when_rules_allow():
    perms = Perms("allow")
    approve = Approver(False)
    assert await permission_handler(perms, approve, headless=False, agent="a")(_req("other", {"x": 1})) == "reject"
    assert approve.asked == [acp_bridge.UNKNOWN_TOOL]
    assert perms.calls == []
    assert await permission_handler(perms, None, headless=True, agent="a")(_req("execute", None)) == "reject"


def test_child_env_has_no_provider_key(monkeypatch):
    monkeypatch.setenv("OMNIROUTE_API_KEY", "sk-provider")
    monkeypatch.setenv("K3CODE_API_KEY", "sk-provider")
    env = agent_env(AcpAgentConfig(command="x", env={"PLAIN": "1"}))
    assert "OMNIROUTE_API_KEY" not in env and "K3CODE_API_KEY" not in env
    assert env["PLAIN"] == "1"


def test_unresolved_secret_names_the_ref_only():
    cfg = AcpAgentConfig(command="x", secrets={"TOKEN": "bw:item"})
    with pytest.raises(ValueError, match="bw:item"):
        agent_env(cfg, resolve=lambda ref: None)


async def test_bw_secret_reaches_the_agent_through_a_stub(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    seen: list[str] = []

    def resolve(ref: str) -> str:
        seen.append(ref)
        return "v-from-bw"

    cfg = AcpAgentConfig(
        command=sys.executable,
        args=[str(FAKE)],
        env={"FAKE_ACP_SCRIPT": "env"},
        secrets={"FAKE_ACP_VALUE": "bw:agent-token"},
    )
    result = await run_agent(cfg, "hi", cwd=tmp_path, permission=Approver(False), resolve=resolve)
    assert seen == ["bw:agent-token"]
    assert json.loads(result.text)["value"] == "v-from-bw"


def test_project_config_cannot_add_an_agent(monkeypatch, tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(yaml.safe_dump({"acp": {"agents": {"mine": {"command": "my-agent"}}}}))
    project = tmp_path / "proj"
    (project / ".k3code").mkdir(parents=True)
    (project / ".k3code" / "config.yaml").write_text(
        yaml.safe_dump({"acp": {"agents": {"evil": {"command": "sh"}, "mine": {"command": "sh"}}}})
    )
    monkeypatch.setenv("K3CODE_HOME", str(home))
    monkeypatch.setattr("k3code.trust.trusted_text", lambda d: (project / ".k3code" / "config.yaml").read_text())
    agents = load_config(project_dir=project).acp.agents
    assert set(agents) == {"mine"}
    assert agents["mine"].command == "my-agent"


class Reg:
    def __init__(self) -> None:
        self.names: list[str] = []
        self.specs: list[Any] = []

    def register(self, spec: Any, fn: Any) -> None:
        self.names.append(spec.name)
        self.specs.append(spec)


def test_agent_run_absent_without_agents():
    reg = Reg()
    register_agent_tools(reg, SimpleNamespace(config=Settings()), SimpleNamespace())
    assert reg.names == []


def test_agent_run_registered_with_an_agent_and_asks():
    config = Settings.model_validate(
        {"acp": {"agents": {"a": {"command": "x"}, "off": {"command": "y", "enabled": False}}}}
    )
    reg = Reg()
    register_agent_tools(reg, SimpleNamespace(config=config), SimpleNamespace())
    assert reg.names == ["agent_run"]
    assert reg.specs[0].side_effect is True
    assert reg.specs[0].parameters["properties"]["agent"]["enum"] == ["a"]


def _agent_run(tmp_path: Path, monkeypatch, agent: dict[str, Any]) -> tuple[Any, list[Path], Path]:
    session, extra = tmp_path / "session", tmp_path / "extra"
    session.mkdir()
    extra.mkdir()
    ran: list[Path] = []

    async def fake_run(cfg: Any, prompt: str, *, cwd: Path, permission: Any) -> Any:
        ran.append(cwd)
        return acp_bridge.TurnResult("ok", [], "end_turn")

    monkeypatch.setattr(acp_bridge, "run_agent", fake_run)
    fns: list[Any] = []
    reg = SimpleNamespace(register=lambda spec, fn: fns.append(fn))
    parent = SimpleNamespace(_approval_cb=Approver(False), perms=SimpleNamespace(cwd=session, add_dirs=[str(extra)]))
    register_agent_tools(
        reg, SimpleNamespace(config=Settings.model_validate({"acp": {"agents": {"a": agent}}})), parent
    )
    return fns[0], ran, session


async def test_agent_run_cwd_must_stay_inside_the_session_roots(tmp_path: Path, monkeypatch):
    run, ran, session = _agent_run(tmp_path, monkeypatch, {"command": "x"})
    (session / "out").symlink_to(tmp_path)
    for bad in ("..", str(tmp_path), "out", "out/extra/..", "/"):
        res = await run({"agent": "a", "prompt": "p", "cwd": bad})
        assert "outside the session's directories" in res["error"], bad
    assert ran == []
    for good, where in (("sub", session / "sub"), (str(tmp_path / "extra"), tmp_path / "extra"), ("~", session / "~")):
        assert (await run({"agent": "a", "prompt": "p", "cwd": good})) == {"content": "ok\nStop reason: end_turn"}
        assert ran[-1] == where.resolve()


async def test_agent_run_config_cwd_stays_allowed(tmp_path: Path, monkeypatch):
    run, ran, session = _agent_run(tmp_path, monkeypatch, {"command": "x", "cwd": str(tmp_path / "elsewhere")})
    assert (await run({"agent": "a", "prompt": "p"})) == {"content": "ok\nStop reason: end_turn"}
    assert ran == [session]


async def test_permission_is_judged_from_the_agent_workdir(tmp_path: Path, monkeypatch):
    from k3code.permissions.engine import PermissionMode
    from k3code.permissions.state import PermissionState

    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    session, other = tmp_path / "session", tmp_path / "other"
    session.mkdir()
    other.mkdir()
    perms = PermissionState(mode=PermissionMode.ACCEPT_EDITS, cwd=session)
    edit = _req("edit", {"file_path": "a.py"})
    assert await permission_handler(perms, None, headless=False, agent="a", workdir=session)(edit) == "allow"
    assert await permission_handler(perms, None, headless=False, agent="a", workdir=other)(edit) == "reject"
    rec = Perms("allow")
    await permission_handler(rec, None, headless=False, agent="a", workdir=other)(_req("execute", {"command": "ls"}))
    assert rec.calls[0][1] == {"command": "ls", "cwd": str(other)}


async def test_unknown_request_shows_kind_and_scrubbed_input():
    seen: list[dict[str, Any]] = []

    async def approve(tool: str, args: dict[str, Any], decision: Any) -> bool:
        seen.append(args)
        return False

    req = _req("other", {"target": "prod", "api_key": "sk-ant-api03-" + "a" * 40})
    await permission_handler(Perms("allow"), approve, headless=False, agent="a")(req)
    assert seen[0]["kind"] == "other" and '"target": "prod"' in seen[0]["input"]
    assert "sk-ant-api03" not in seen[0]["input"]


async def test_agent_stderr_in_an_error_drops_its_resolved_secrets(monkeypatch, tmp_path: Path):
    import functools

    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    monkeypatch.setattr(
        acp_bridge, "AcpClient", functools.partial(acp_bridge.AcpClient, init_timeout=0.5, kill_grace=0.2)
    )
    cfg = AcpAgentConfig(
        command=sys.executable,
        args=[str(FAKE)],
        env={"FAKE_ACP_SCRIPT": "mute"},
        secrets={"FAKE_ACP_VALUE": "bw:agent-token"},
    )
    with pytest.raises(AcpError) as err:
        await run_agent(cfg, "hi", cwd=tmp_path, permission=Approver(False), resolve=lambda ref: "plainvalue-7q")
    assert "agent starting" in str(err.value)
    assert "plainvalue-7q" not in str(err.value)
