"""read_yaml raises ConfigSyntaxError (never YAMLError) and keeps the file's text out of the error."""

from __future__ import annotations

import pytest
import yaml

from k3code import confio
from k3code.commands import config_cmd

BROKEN = 'providers:\n  - name: x\n    api_key: "SNIPPETMARK\n'


def test_syntax_error(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(BROKEN)
    with pytest.raises(confio.ConfigSyntaxError) as ei:
        confio.read_yaml(p)
    e = ei.value
    assert isinstance(e, confio.ConfigError) and not isinstance(e, yaml.YAMLError)
    assert "not valid YAML" in str(e) and "line" in str(e)
    assert "SNIPPETMARK" not in str(e) and "SNIPPETMARK" not in repr(e.__cause__)
    assert e.__cause__ is None


@pytest.mark.parametrize("text", ["a:\n\t- b\n", "a: [1, 2"])
def test_other_syntax_errors(tmp_path, text):
    p = tmp_path / "c.yaml"
    p.write_text(text)
    with pytest.raises(confio.ConfigSyntaxError):
        confio.read_yaml(p)


def test_not_utf8_and_shapes(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_bytes(b"\xff\xfe a: 1")
    with pytest.raises(confio.ConfigSyntaxError, match="not valid UTF-8"):
        confio.read_yaml(p)
    p.write_text("- a\n- b\n")
    with pytest.raises(confio.ConfigError, match="top level must be a mapping") as ei:
        confio.read_yaml(p)
    assert not isinstance(ei.value, confio.ConfigSyntaxError)
    assert confio.read_yaml(tmp_path / "missing.yaml") == {}


def test_nested_too_deeply(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("[" * 100000)
    with pytest.raises(confio.ConfigError):
        confio.read_yaml(p)


def test_config_set_leaves_broken_file_untouched(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(BROKEN)
    before = p.read_bytes()
    with pytest.raises(confio.ConfigError):
        config_cmd.config_set(p, "theme", "dark")
    assert p.read_bytes() == before
    assert not list(tmp_path.glob("config.yaml.bak-*"))


def test_file_keys_survives_broken_config(tmp_path, monkeypatch):
    from k3code.gateway import server as gw

    user, proj = tmp_path / "user.yaml", tmp_path / "proj.yaml"
    user.write_text(BROKEN)
    proj.write_text("max_turns: 3\n")
    monkeypatch.setattr(gw, "_user_cfg", lambda: user)
    monkeypatch.setattr(gw, "_proj_cfg", lambda base: proj)
    assert gw._file_keys(tmp_path) == {"max_turns"}
