"""mcp.servers.<name>.bearer_secret: a secret ref (env:NAME | bw:ITEM) resolved at connect time, never stored."""

from __future__ import annotations

import pytest
import yaml
from pydantic import ValidationError

from k3code.config import McpServerConfig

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
