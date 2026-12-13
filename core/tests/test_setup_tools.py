"""The setup `tools` step: the toolset's tier 1 MCP seed, the tier 2 offers, and how it shares mcp.servers."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from k3code import confio
from k3code.cli import cli
from k3code.paths import user_config_path
from k3code.setup.prompter import AnswerPrompter, AnswersError
from k3code.setup.wizard import run_setup
from k3code.toolset import default_seed
from test_setup import ANSWERS

TIER1 = {"context7", "playwright", "codebase-memory-mcp", "fetch", "serena"}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / ".k3code"))
    monkeypatch.setenv("K3CODE_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    for k in ("OMNIROUTE_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path


def _servers() -> dict[str, dict[str, object]]:
    return confio.read_yaml(user_config_path())["mcp"]["servers"]


def _strings(node: object) -> list[str]:
    if isinstance(node, dict):
        return [s for v in node.values() for s in _strings(v)]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v)]
    return [node] if isinstance(node, str) else []


def test_full_setup_seeds_the_tier1_servers_next_to_the_users_own(env: Path) -> None:
    answers = env / "answers.yaml"
    answers.write_text(yaml.safe_dump(ANSWERS))
    r = CliRunner().invoke(cli, ["setup", "--non-interactive", "--answers", str(answers), "--no-probe"])
    assert r.exit_code == 0, r.output
    servers = _servers()
    assert set(servers) == TIER1 | {"docs"}
    assert servers["docs"] == {"url": "http://127.0.0.1:9/mcp"}
    assert servers["context7"] == {"url": "https://mcp.context7.com/mcp"}
    from k3code.toolset import looks_like_secret

    cfg = confio.read_yaml(user_config_path())
    assert not [s for s in _strings(cfg) if looks_like_secret(s) or "SECRET" in s]


def test_tools_rerun_keeps_what_is_there_and_never_reseeds(env: Path) -> None:
    confio.write_yaml(
        user_config_path(),
        {"mcp": {"servers": {"context7": {"url": "https://mcp.context7.com/mcp"}, "docs": {"url": "http://x.test"}}}},
    )
    run_setup(AnswerPrompter({}), only_step="tools", do_probe=False)
    assert set(_servers()) == {"context7", "docs"}  # playwright & co were removed by the user: they stay removed

    run_setup(AnswerPrompter({"tools": {"github": True}}), only_step="tools", do_probe=False)
    assert _servers()["github"] == {
        "url": "https://api.githubcopilot.com/mcp/",
        "bearer_env": "GITHUB_PERSONAL_ACCESS_TOKEN",
    }
    assert {"context7", "docs"} <= set(_servers())

    run_setup(
        AnswerPrompter({"tools": {"metamcp": True, "metamcp_url": "https://meta.test/mcp", "metamcp_env": "META_KEY"}}),
        only_step="tools",
        do_probe=False,
    )
    servers = _servers()
    assert servers["metamcp"] == {"url": "https://meta.test/mcp", "bearer_env": "META_KEY"}
    assert "github" in servers  # turned on before, so it defaults to on


def test_tools_step_seeds_only_when_mcp_servers_is_absent(env: Path) -> None:
    confio.write_yaml(user_config_path(), {"output_style": "concise"})
    run_setup(AnswerPrompter({}), only_step="tools", do_probe=False)
    assert _servers() == default_seed()
    assert set(default_seed()) == TIER1


def test_integrations_rerun_keeps_the_toolset_servers(env: Path) -> None:
    confio.write_yaml(
        user_config_path(),
        {"mcp": {"servers": {"context7": {"url": "https://mcp.context7.com/mcp"}, "docs": {"url": "http://x.test"}}}},
    )
    run_setup(AnswerPrompter({"integrations": {"mcp": []}}), only_step="integrations", do_probe=False)
    assert _servers() == {"context7": {"url": "https://mcp.context7.com/mcp"}}


@pytest.mark.parametrize(
    "tools",
    [
        {"github": True, "github_env": "ghp_" + "a1" * 18},  # a pasted token, not its env var name
        {"github": True, "github_env": "not a name"},
        {"metamcp": True, "metamcp_url": "meta.test/mcp"},
    ],
)
def test_tools_step_rejects_a_bad_answer(env: Path, tools: dict[str, object]) -> None:
    with pytest.raises(AnswersError):
        run_setup(AnswerPrompter({"tools": tools}), only_step="tools", do_probe=False)
    assert not user_config_path().is_file() or "github" not in str(confio.read_yaml(user_config_path()))


def test_answers_file_accepts_the_tools_keys(tmp_path: Path) -> None:
    f = tmp_path / "a.yaml"
    f.write_text(yaml.safe_dump({"tools": {"github": True, "metamcp_url": "https://m.test"}}))
    AnswerPrompter.from_file(f)
    f.write_text(yaml.safe_dump({"tools": {"bogus": True}}))
    with pytest.raises(AnswersError):
        AnswerPrompter.from_file(f)


_UNREACHABLE = """
[[tool]]
id = "gone"
kind = "mcp"
tier = 1
description = "a stdio server whose binary does not exist"
command = "/nonexistent/k3code-mcp-binary"

[[tool]]
id = "closed"
kind = "mcp"
tier = 1
description = "an HTTP server on a closed port"
url = "http://127.0.0.1:9/mcp"
"""


def test_fast_onboarding_seeds_and_unreachable_seeds_do_not_block_startup(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from k3code import toolset
    from k3code.config import load_config
    from k3code.mcpclient import McpManager

    path = env / "toolset.toml"
    path.write_text(_UNREACHABLE)
    monkeypatch.setattr(toolset, "TOOLSET_PATH", path)
    monkeypatch.chdir(env)
    answers = env / "answers.yaml"
    answers.write_text(yaml.safe_dump({"onboard": {"mode": "fast", "provider": "claude-cli"}}))
    r = CliRunner().invoke(cli, ["onboard", "--answers", str(answers), "--no-probe"])
    assert r.exit_code == 0, r.output
    servers = load_config(project_dir=env).mcp.servers
    assert set(servers) == {"gone", "closed"}

    async def start() -> dict[str, str]:
        mgr = McpManager(servers)
        try:
            await asyncio.wait_for(mgr.ensure_started(), 15)
            return {s.name: s.status for s in mgr.states()}
        finally:
            await mgr.close()

    assert asyncio.run(start()) == {"gone": "failed", "closed": "failed"}


@pytest.mark.parametrize(
    ("tools", "args"),
    [
        ({"obscura": True}, ["mcp"]),
        ({"obscura": True, "obscura_stealth": False}, ["mcp"]),
        ({"obscura": True, "obscura_stealth": True}, ["--stealth", "mcp"]),
        ({"obscura": False, "obscura_stealth": True}, None),
        ({}, None),
    ],
)
def test_tools_step_offers_the_stdio_obscura_and_its_stealth_variant_apart(
    env: Path, tools: dict[str, object], args: list[str] | None
) -> None:
    run_setup(AnswerPrompter({"tools": tools}), only_step="tools", do_probe=False)
    servers = _servers()
    if args is None:
        assert "obscura" not in servers
    else:  # the binary is not looked for: this host need not have obscura installed
        assert servers["obscura"] == {"command": "obscura", "args": args}


@pytest.mark.parametrize("key", ["obscura", "obscura_stealth"])
@pytest.mark.parametrize("value", ["yes", 1, ["mcp"]])
def test_tools_step_rejects_a_non_bool_obscura_answer(env: Path, key: str, value: object) -> None:
    with pytest.raises(AnswersError):
        run_setup(AnswerPrompter({"tools": {"obscura": True, key: value}}), only_step="tools", do_probe=False)
    assert not user_config_path().is_file() or "obscura" not in str(confio.read_yaml(user_config_path()))


def test_answers_file_accepts_the_obscura_keys(tmp_path: Path) -> None:
    f = tmp_path / "a.yaml"
    f.write_text(yaml.safe_dump({"tools": {"obscura": True, "obscura_stealth": False}}))
    AnswerPrompter.from_file(f)


class _Interactive(AnswerPrompter):
    interactive = True

    def __init__(self, answers: dict[str, object]) -> None:
        super().__init__(answers)
        self.asked: list[str] = []
        self.said: list[str] = []

    def confirm(self, key: str, message: str, default: bool = True) -> bool:
        self.asked.append(key)
        return super().confirm(key, message, default)

    def say(self, text: str = "") -> None:
        self.said.append(text)


def test_interactive_tools_step_shows_the_note_and_asks_stealth_separately(env: Path) -> None:
    p = _Interactive({"tools": {"obscura": True}})
    run_setup(p, only_step="tools", do_probe=False)
    assert p.asked.index("tools.obscura") < p.asked.index("tools.obscura_stealth")
    assert any("obscura" in s and "--stealth" in s for s in p.said)
    assert _servers()["obscura"] == {"command": "obscura", "args": ["mcp"]}  # stealth defaults to no


def test_excluded_entries_are_never_offered() -> None:
    from k3code.setup.steps import _offered_tools
    from k3code.toolset import load_toolset

    offered = {e.id for e in _offered_tools()}
    assert "obscura" in offered
    assert not offered & {e.id for e in load_toolset() if e.excluded}
    assert "context-mode" not in offered
