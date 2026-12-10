"""``reasoning_effort`` on an openai provider entry: a local server (Maya/Inkling, llama.cpp front ends) that reads
the field gets it on every request, /effort still wins for the turns it sets, and an entry without the option sends
nothing (the old behaviour)."""

from __future__ import annotations

import pytest

from k3code.config import ProviderEntry
from k3code.providers import effort as effort_mod
from k3code.providers.openai_compat import OpenAICompatProvider
from k3code.providers.types import Message


def provider(effort: str | None = None) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        name="local", base_url="http://127.0.0.1:18000/v1", api_key="", keyless=True, reasoning_effort=effort
    )


def payload(p: OpenAICompatProvider, model: str = "inkling") -> dict:
    return p._payload([Message(role="user", content="hi")], [], model, max_tokens=100, temperature=None)


def test_an_entry_without_the_option_sends_no_effort():
    assert "reasoning_effort" not in payload(provider())


def test_the_static_effort_is_sent_on_every_request():
    p = provider("none")
    assert payload(p)["reasoning_effort"] == "none"
    assert payload(p)["reasoning_effort"] == "none"


def test_slash_effort_wins_for_the_turn_it_sets():
    token = effort_mod.REASONING_EFFORT.set("high")
    try:
        assert payload(provider("none"))["reasoning_effort"] == "high"
    finally:
        effort_mod.REASONING_EFFORT.reset(token)


def test_an_openai_reasoning_model_keeps_its_own_rule():
    token = effort_mod.REASONING_EFFORT.set("xhigh")
    try:
        assert payload(provider("none"), model="gpt-5")["reasoning_effort"] == "high"
    finally:
        effort_mod.REASONING_EFFORT.reset(token)


def test_the_entry_normalises_and_rejects_nonsense():
    entry = ProviderEntry(
        name="m", kind="openai", api_key_env="TEST_KEY", base_url="http://127.0.0.1:18000/v1", reasoning_effort=" None "
    )
    assert entry.reasoning_effort == "none"
    assert (
        ProviderEntry(
            name="m", kind="openai", api_key_env="TEST_KEY", base_url="http://x/v1", reasoning_effort="0.9"
        ).reasoning_effort
        == "0.9"
    )
    assert (
        ProviderEntry(name="m", kind="openai", api_key_env="TEST_KEY", base_url="http://x/v1").reasoning_effort is None
    )
    with pytest.raises(ValueError):
        ProviderEntry(
            name="m", kind="openai", api_key_env="TEST_KEY", base_url="http://x/v1", reasoning_effort="no way!"
        )
