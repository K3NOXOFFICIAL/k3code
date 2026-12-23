"""An empty base_url must be rejected at load, not passed through to the providers."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from k3code.config import load_config


@pytest.fixture
def home_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A user config whose one provider names its base_url as an empty string."""
    monkeypatch.setenv("K3_TEST_KEY", "secret-value")
    cfg_dir = Path(os.environ["K3CODE_HOME"])
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.yaml").write_text(
        "providers:\n  - name: empty-base\n    kind: openai\n    base_url: \"\"\n    api_key_env: K3_TEST_KEY\n"
        "    models: {default: m}\n"
    )
    return tmp_path


def test_empty_base_url_is_rejected_at_load(home_config: Path):
    """``base_url: ""`` passes the old "is the key present" check but is no endpoint: it must fail at load."""
    with pytest.raises(ValidationError) as exc:
        load_config(project_dir=home_config)
    assert "base_url" in str(exc.value)


def test_empty_base_url_via_settings():
    """Same check when Settings is built directly (no load_config)."""
    from k3code.config import Settings

    with pytest.raises(ValidationError, match="base_url"):
        Settings(
            providers=[
                {
                    "name": "p",
                    "kind": "openai",
                    "base_url": "",
                    "api_key_env": "K",
                    "models": {"default": "m"},
                }
            ]
        )


def test_whitespace_base_url_is_rejected():
    """A base_url of only whitespace is not an endpoint either."""
    from k3code.config import Settings

    with pytest.raises(ValidationError, match="base_url"):
        Settings(
            providers=[
                {
                    "name": "p",
                    "kind": "anthropic",
                    "base_url": "   ",
                    "api_key_env": "K",
                    "models": {"default": "m"},
                }
            ]
        )