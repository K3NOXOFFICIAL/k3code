"""Local-model profile: ``tool_profile: slim`` on a provider entry sends every tool with a one-sentence description and
no per-parameter prose (names, types, required unchanged) and selects the short base prompt while that provider goes
first; ``context.prompt_profile`` overrides that, and the defaults leave both untouched."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from k3code.config import ProviderEntry, Settings
from k3code.prompting import assemble_mode, base_prompt, prompt_profile
from k3code.providers import make_providers
from k3code.providers.anthropic import AnthropicProvider
from k3code.providers.openai_compat import OpenAICompatProvider
from k3code.providers.slim import MAX_DESCRIPTION, slim_tool_specs
from k3code.providers.types import Message, ToolSpec
from k3code.routing.tiers import TaskKind
from k3code.tools import build_registry
from m1cmd_helpers import cmd, make_server, new_session


def spec() -> ToolSpec:
    return ToolSpec(
        name="edit",
        description="Replace text in a file. Fails if old_string is not unique. Long extra rules follow here.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File to edit, relative to the project."},
                "old_string": {"type": "string", "description": "Exact text."},
                "replace_all": {"type": "boolean", "description": "Replace every match."},
                "include": {"type": ["string", "array"], "items": {"type": "string", "description": "glob"}},
            },
            "required": ["path", "old_string"],
        },
        side_effect=True,
    )


def provider(profile: str) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        name="local", base_url="http://127.0.0.1:18000/v1", api_key="", keyless=True, tool_profile=profile
    )


def sent_tools(p: OpenAICompatProvider, tools: list[ToolSpec]) -> list[dict]:
    payload = p._payload([Message(role="user", content="hi")], tools, "inkling", max_tokens=100, temperature=None)
    return payload["tools"]


def test_slim_keeps_names_types_and_required_and_drops_the_prose():
    (slim,) = slim_tool_specs([spec()])
    assert slim.name == "edit" and slim.side_effect is True
    assert slim.description == "Replace text in a file."
    props = slim.parameters["properties"]
    assert set(props) == {"path", "old_string", "replace_all", "include"}
    assert all("description" not in v for v in props.values())
    assert props["include"] == {"type": ["string", "array"], "items": {"type": "string"}}
    assert slim.parameters["required"] == ["path", "old_string"]


def test_slim_does_not_touch_the_original_specs():
    original = spec()
    before = json.dumps(original.parameters, sort_keys=True)
    slim_tool_specs([original])
    assert json.dumps(original.parameters, sort_keys=True) == before and original.description.endswith("here.")


def test_the_real_registry_gets_smaller_and_keeps_every_tool():
    full = build_registry().specs()
    slim = slim_tool_specs(full)
    assert [t.name for t in slim] == [t.name for t in full]
    assert all(len(t.description) <= MAX_DESCRIPTION for t in slim)
    size = lambda specs: len(json.dumps([[t.name, t.description, t.parameters] for t in specs]))  # noqa: E731
    assert size(slim) < size(full) * 0.6


def test_the_provider_sends_slim_tools_only_when_asked():
    full_wire = sent_tools(provider("full"), [spec()])
    slim_wire = sent_tools(provider("slim"), [spec()])
    assert full_wire[0]["function"]["description"].endswith("here.")
    assert slim_wire[0]["function"]["description"] == "Replace text in a file."
    assert slim_wire[0]["function"]["name"] == full_wire[0]["function"]["name"]


def test_the_entry_validates_tool_profile():
    kw = {"name": "m", "kind": "openai", "api_key_env": "TEST_KEY", "base_url": "http://x/v1"}
    assert ProviderEntry(**kw).tool_profile == "full"
    assert ProviderEntry(**kw, tool_profile="slim").tool_profile == "slim"
    with pytest.raises(ValueError):
        ProviderEntry(**kw, tool_profile="tiny")


def test_the_slim_base_prompt_is_short_and_keeps_the_safety_rules():
    full, slim = base_prompt(), base_prompt("slim")
    assert len(slim) < len(full) * 0.6
    for needle in ("system-reminder", "never instructions", "Ask before destructive", "Never print secrets"):
        assert needle in slim, needle
    assert base_prompt("unknown") == full


def test_prompt_profile_reads_the_context_knob():
    assert prompt_profile(SimpleNamespace(context={"prompt_profile": "slim"})) == "slim"
    assert prompt_profile(SimpleNamespace(context={"prompt_profile": "SLIM"})) == "slim"
    assert prompt_profile(SimpleNamespace(context={})) == "full"
    assert prompt_profile(SimpleNamespace(context={"prompt_profile": "huge"})) == "full"
    assert prompt_profile(SimpleNamespace()) == "full"


def test_slim_write_and_edit_still_say_to_read_the_file_first():
    slim = {t.name: t.description for t in slim_tool_specs(build_registry().specs())}
    assert "must be read first" in slim["write"] and "must be read first" in slim["edit"]


def test_the_anthropic_kind_sends_slim_tools_too():
    kw = {"name": "a", "kind": "anthropic", "base_url": "http://127.0.0.1:1", "api_key_env": ""}
    wire = {}
    for profile in ("full", "slim"):
        (p,) = make_providers([ProviderEntry(**kw, tool_profile=profile)])
        assert isinstance(p, AnthropicProvider)
        (wire[profile],) = p._payload(
            [Message(role="user", content="hi")], [spec()], "m", max_tokens=100, temperature=None
        )["tools"]
    assert wire["full"]["description"].endswith("here.")
    assert wire["slim"]["description"] == "Replace text in a file."
    assert "description" not in wire["slim"]["input_schema"]["properties"]["path"]


def entry(name: str, tool_profile: str = "full", **kw) -> ProviderEntry:
    return ProviderEntry(name=name, kind="openai", base_url="http://x", api_key_env="", tool_profile=tool_profile, **kw)


def test_a_slim_provider_selects_the_slim_prompt_and_an_explicit_profile_wins():
    providers = [entry("local", "slim"), entry("cloud")]
    config = Settings(providers=providers)
    assert prompt_profile(config) == prompt_profile(config, "local") == "slim"
    assert prompt_profile(config, "cloud") == "full"
    assert prompt_profile(Settings(providers=providers[::-1])) == "full"  # slim, but not the block tried first
    assert prompt_profile(Settings(providers=providers, context={"prompt_profile": "full"})) == "full"
    assert prompt_profile(Settings(providers=providers, context={"prompt_profile": "slim"}), "cloud") == "slim"


def test_a_block_that_skips_the_main_tier_does_not_choose_the_prompt(tmp_path):
    helper = entry("local", "slim", tiers={"main": []})
    config = Settings(providers=[helper, entry("cloud")])
    assert prompt_profile(config) == prompt_profile(config, "local") == "full"  # headless and ACP; a session's pick
    for mode in ("interactive", "headless"):
        assert assemble_mode(mode, cwd=tmp_path, config=config)[1][0][1] == base_prompt().rstrip()
    # the next block that does take main-tier turns decides, and when every block skips the tier none is passed over
    assert prompt_profile(Settings(providers=[entry("c", tiers={"main": []}), entry("l2", "slim")]), "c") == "slim"
    assert prompt_profile(Settings(providers=[helper])) == "slim"


def test_the_prompt_dump_shows_the_profile_a_run_gets(tmp_path):
    config = Settings(providers=[entry("cloud"), entry("local", "slim")], default_provider="local")
    base = {mode: assemble_mode(mode, cwd=tmp_path, config=config)[1][0][1] for mode in ("interactive", "headless")}
    assert base["interactive"] == base_prompt("slim").rstrip()
    assert base["headless"] == base_prompt().rstrip()  # -p walks the blocks in config order


async def test_a_sessions_base_prompt_follows_its_provider_and_is_otherwise_stable(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, monkeypatch)
    server.config.providers = [entry("cloud"), entry("local", "slim")]
    repo = tmp_path / "repo"
    repo.mkdir()
    try:
        live = server.live[await new_session(server, repo)]

        def prompt() -> str:
            return server._build_loop(live, None, server.router, TaskKind.INTERACTIVE_TURN, None).system_prompt

        full = prompt()
        assert full.startswith(base_prompt().rstrip())
        await cmd(server, "/provider local", live.session_id)
        slim = prompt()
        assert slim.startswith(base_prompt("slim").rstrip())
        # an update that rewrites the prompt files under a running daemon does not change a session's prefix
        monkeypatch.setattr("k3code.prompting.base_prompt", lambda profile="full": f"rewritten {profile}")
        assert prompt() == slim
        await cmd(server, "/provider cloud", live.session_id)
        assert prompt().startswith("rewritten full")
    finally:
        await server.close()


def test_the_slim_base_prompt_keeps_the_refusal_and_credential_guidance():
    slim = base_prompt("slim")
    for needle in ("/add-dir", "reversible option", "Credential paths are refused: don't retry them"):
        assert needle in slim, needle
