"""Local-model profile: ``tool_profile: slim`` on an openai provider entry sends every tool with a one-sentence
description and no per-parameter prose (names, types, required unchanged), ``context.prompt_profile: slim`` selects the
short base prompt, and the defaults leave both untouched."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from k3code.config import ProviderEntry
from k3code.prompting import base_prompt, prompt_profile
from k3code.providers.openai_compat import OpenAICompatProvider
from k3code.providers.slim import MAX_DESCRIPTION, slim_tool_specs
from k3code.providers.types import Message, ToolSpec
from k3code.tools import build_registry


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
