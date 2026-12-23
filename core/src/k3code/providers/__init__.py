"""Provider factory."""

from __future__ import annotations

from typing import Any

from k3code.config import ProviderEntry
from k3code.providers.anthropic import AnthropicProvider
from k3code.providers.base import Provider
from k3code.providers.claude_cli import ClaudeCliProvider
from k3code.providers.fake import FakeProvider, fake_provider_requested, load_fake_steps
from k3code.providers.openai_compat import OpenAICompatProvider


def provider_signature(entry: ProviderEntry) -> dict[str, Any]:
    """What of a config entry is baked into its provider instance (endpoint, key, claude-cli options).

    The model lists are left out: the routers read them from the config, so editing them never needs a new provider.
    A field added to ``ProviderEntry`` is part of the signature until it is excluded here.
    """
    return entry.model_dump(exclude={"models", "descriptions", "tiers", "aliases"})


def make_providers(entries: list[ProviderEntry]) -> list[Provider]:
    """Create provider instances from config entries."""
    # K3CODE_FAKE_PROVIDER=<script.json> replaces every real provider with a
    # scripted FakeProvider (one per configured entry, so the chain still
    # fails over). Used by tests and offline smoke runs.
    if script_path := fake_provider_requested():
        steps = load_fake_steps(script_path)
        return [FakeProvider(name=entry.name, steps=list(steps)) for entry in entries] or [
            FakeProvider(name="fake", steps=steps)
        ]

    providers: list[Provider] = []
    for entry in entries:
        if entry.kind == "openai":
            providers.append(
                OpenAICompatProvider(
                    name=entry.name,
                    base_url=entry.base_url,
                    api_key=entry.api_key,
                    keyless=not entry.api_key_env,
                    prompt_cache=entry.prompt_cache,
                    cache_models=entry.cache_models,
                    reasoning_effort=entry.reasoning_effort,
                    tool_profile=entry.tool_profile,
                    repair_text_calls=entry.repair_text_calls,
                    first_event_timeout=entry.stall_first_seconds,
                    idle_timeout=entry.stall_idle_seconds,
                )
            )
        elif entry.kind == "anthropic":
            providers.append(
                AnthropicProvider(
                    name=entry.name,
                    base_url=entry.base_url,
                    api_key=entry.api_key,
                    keyless=not entry.api_key_env,
                    prompt_cache=entry.prompt_cache,
                    prompt_cache_ttl=entry.prompt_cache_ttl,
                    tool_profile=entry.tool_profile,
                    repair_text_calls=entry.repair_text_calls,
                    first_event_timeout=entry.stall_first_seconds,
                    idle_timeout=entry.stall_idle_seconds,
                )
            )
        elif entry.kind == "claude-cli":
            providers.append(
                ClaudeCliProvider(
                    name=entry.name,
                    thinking_tokens=entry.thinking_tokens,
                    thinking_models=entry.thinking_models,
                    effort=entry.effort,
                    persistent=entry.persistent,
                    max_sessions=entry.max_sessions,
                    idle_seconds=entry.idle_seconds,
                    timeout=entry.timeout_seconds,
                )
            )
    return providers


__all__ = [
    "make_providers",
    "provider_signature",
    "Provider",
    "OpenAICompatProvider",
    "AnthropicProvider",
    "ClaudeCliProvider",
    "FakeProvider",
]
